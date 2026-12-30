# -*- coding: utf-8 -*-
"""Qwen 识别结果 → Resolve 转录结构（doc）的构造、校验与时间码工具。"""
import io
import os
import re

try:
    import tctime as _TC
except ImportError:            # 被单独拷走时退回相对目录
    from . import tctime as _TC

SENT_END = "。！？!?…"
_PUNCT = set(SENT_END + "，,、；;：:（）()《》【】〈〉“”‘’\"'…—·,.!?")
_PUNCT_STRIP = re.compile("[" + re.escape("".join(sorted(_PUNCT))) + "]+")
# 任何标点出现在词首时（上一块末尾标点被 ASR 切到了下一块开头，如 '"那'、
# '《神农本草经》'、'“叫'），Resolve「从转录生成字幕」都会把该词一路重复到段尾，
# 产生超长字幕；构建 doc 时把词首标点挪回前一个词末尾（正文逐字不变，只改词边界）。
_LEAD_CLOSERS = set(_PUNCT)


def strip_punctuation(text):
    """去掉标点，不动时间戳（标点本来就粘在前一个字上，删了不影响对齐）。"""
    return _PUNCT_STRIP.sub("", text or "")


# ── 标点等级（2026-12-30，自然断句用）──────────────────────────────────
# 与 direct_hook.js 的 wrapEndKind 完全一致：2=句末、1=分句、0=无。
# 即使 strip_punct=True 把标点从词文本里删掉，也要把等级随词表带给钩子，
# 让「从音频创建字幕」在无标点字幕文本上仍能按原句读断行。
_SENT_END_CH = "。！？!?…．."
_CLAUSE_CH = "，,、；;：:—～~"
_TRAIL_CLOSERS = " \t\r\n\u3000\"'\u201d\u2019)）]】」』》"


def punct_level(text):
    """词尾标点等级：2=句末（。！？!?…）、1=分句（，、；：等）、0=无。"""
    s = (text or "").rstrip(_TRAIL_CLOSERS)
    if not s:
        return 0
    ch = s[-1]
    if ch in _SENT_END_CH:
        return 2
    if ch in _CLAUSE_CH:
        return 1
    return 0


def without_word_aux(doc):
    """官方 SetTranscription 用的副本：去掉内部辅助键（如 p），只留契约字段。"""
    out = {}
    for k, v in (doc or {}).items():
        if k != "segments":
            out[k] = v
    segs = []
    for sg in (doc or {}).get("segments") or []:
        ns = dict(sg)
        if isinstance(ns.get("words"), list):
            ns["words"] = [{k2: v2 for k2, v2 in w.items() if k2 != "p"} if isinstance(w, dict) else w
                           for w in ns["words"]]
        segs.append(ns)
    out["segments"] = segs
    return out


# ── SRT 解析 ────────────────────────────────────────────────────────




# ── 时间线 → 源时间映射 ─────────────────────────────────────────────
def timeline_clips(tl, kinds=("video",), require_media=False, dedupe=False):
    """列出时间线片段：rec0/rec1/src0/speed/item。按 rec0 排序。

    kinds 默认只扫视频轨；纯音频项目传 ("audio",)。
    require_media=True：跳过取不到媒体池项的片段（标题/生成器/调整层等，
    它们没有可替换的素材转录，留着会挡住同时间线的音频轨）。
    dedupe=True：视频与链接音频指向同一素材且时间范围相同时只留一条。
    """
    clips = []
    seen = set()
    for kind in kinds:
        try:
            n = tl.GetTrackCount(kind) or 0
        except Exception:
            n = 0
        for i in range(1, n + 1):
            try:
                items = tl.GetItemListInTrack(kind, i) or []
            except Exception:
                items = []
            for it in items:
                mi = None
                if require_media:
                    try:
                        mi = it.GetMediaPoolItem()
                    except Exception:
                        mi = None
                    if mi is None:
                        continue
                try:
                    sp = it.GetSpeed()
                    if isinstance(sp, dict):      # 21.x 返回 {'Percentage':..,'PitchCorrection':..}
                        sp = sp.get("Percentage", 100.0)
                    speed = float(sp or 100.0) / 100.0
                except Exception:
                    speed = 1.0
                if speed <= 0:
                    speed = 1.0
                try:
                    c = {
                        "rec0": int(round(float(it.GetStart() or 0))),
                        "rec1": int(round(float(it.GetEnd() or 0))),
                        "src0": int(round(float(it.GetSourceStartFrame() or 0))),
                        "speed": speed,
                        "name": it.GetName() or "",
                        "item": it,
                    }
                    if dedupe:
                        uid = ""
                        if require_media and mi is not None:
                            try:
                                uid = mi.GetUniqueId() or mi.GetName()
                            except Exception:
                                uid = c["name"]
                        key = (uid or c["name"], c["rec0"], c["rec1"], c["src0"], c["speed"])
                        if key in seen:
                            continue
                        seen.add(key)
                    clips.append(c)
                except Exception:
                    continue
    clips.sort(key=lambda c: c["rec0"])
    return clips


def all_timeline_clips(tl):
    """视频 + 音频轨上有媒体池素材的片段（去重、跳过标题/生成器等）。

    原生转录、导回字幕、重计时都该用它：只扫视频轨会在「V1 是标题、
    A1 才是有声素材」或纯音频时间线上漏掉整条语音。
    """
    return timeline_clips(tl, kinds=("video", "audio"),
                          require_media=True, dedupe=True)







# ── 组段 + 时间码 ───────────────────────────────────────────────────
def fmt_tc(frame, fps, drop_frame=False):
    """帧号 → Resolve 时间码。29.97/59.94 丢帧时输出 HH:MM:SS;FF。"""
    return _TC.frame_to_tc(frame, fps, drop_frame=drop_frame)


def tc_to_frame(tc, fps, drop_frame=None):
    """HH:MM:SS:FF / HH:MM:SS;FF → 帧号。非法返回 None。"""
    return _TC.tc_to_frame(tc, fps, drop_frame=drop_frame)


def drop_frame_of(obj):
    """读工程/时间线的 Drop-Frame 开关（'0'/'1'，见官方 ProjectSettings）。

    对象可以是 Project 或 Timeline；查询失败一律当 False，不抛异常。
    """
    if obj is None:
        return False
    val = None
    try:
        if hasattr(obj, "GetSetting"):
            val = obj.GetSetting("timelineDropFrameTimecode")
    except Exception:
        val = None
    if val is None or str(val).strip() == "":
        try:
            if hasattr(obj, "GetSettings"):
                d = obj.GetSettings() or {}
                if isinstance(d, dict):
                    val = d.get("timelineDropFrameTimecode")
        except Exception:
            val = None
    return str(val or "").strip().lower() in ("1", "true", "yes", "df", "on")


def format_doc_tc(doc, fps, drop_frame=False):
    """把 doc 里所有段/词时间码统一成指定 DF/NDF 格式（帧号不变）。

    用途：项目 DF 设置与 doc 当前时间码格式不一致时（例如从 NDF 伴生文件
    导回 DF 工程），写前统一成 Resolve 期望的格式，避免 SetTranscription
    把时间码按另一种规则解读导致整体错位。
    """
    def _cv(tc):
        if tc is None or (isinstance(tc, str) and not tc.strip()):
            return tc
        fr = tc_to_frame(tc, fps, drop_frame=None)
        if fr is None:
            return tc
        return fmt_tc(fr, fps, bool(drop_frame))

    out = {}
    for k, v in (doc or {}).items():
        if k != "segments":
            out[k] = v
    segs = []
    for sg in (doc or {}).get("segments") or []:
        ns = dict(sg)
        for k in ("start", "end"):
            if k in ns:
                ns[k] = _cv(ns[k])
        if isinstance(ns.get("words"), list):
            nw = []
            for w in ns["words"]:
                if isinstance(w, dict):
                    w2 = dict(w)
                    for k in ("start", "end"):
                        if k in w2:
                            w2[k] = _cv(w2[k])
                    nw.append(w2)
                else:
                    nw.append(w)
            ns["words"] = nw
        segs.append(ns)
    out["segments"] = segs
    return out


def media_start_frame(media, fps, drop_frame=False):
    """素材源时间码基准：Start TC 对应的帧号（0 = 从 00:00:00:00 起算）。

    ★ 21.2.2 官方文档「Setting a Transcription」与 SKILLS 都写明：转录的
      段/词时间码是【素材源时间码】，从素材片段的 Start TC 起算；而我们的
      ASR 时间（提取音频后从 0 起算）和 TimelineItem.GetSourceStartFrame()
      都是【文件 0 帧】基准（真机实测：Start TC=01:00:00:00 的素材放进
      01:00:00:00 的时间线，GetSourceStartFrame() 仍然是 0）。
      写回转录前要加上这个基准；从转录生成给人看的 SRT 时再减回去。
    ★ Drop-Frame：Start TC 字符串自带分号时按丢帧换算；工程是 DF 但
      返回了冒号格式时由调用方传 drop_frame=True。
    """
    if media is None:
        return 0
    try:
        tc = str(media.GetClipProperty("Start TC") or "").strip()
    except Exception:
        tc = ""
    f = None
    if tc:
        df = True if _TC.is_df_tc(tc) else (True if drop_frame else None)
        f = tc_to_frame(tc, fps, drop_frame=df)
    if f is None or f < 0:
        return 0
    return int(f)


_JIEBA = {"mod": None, "tried": False, "udict": None}
_UDICT = {"key": None, "words": []}     # 用户词典缓存：(mtime, size) -> 词列表


def _udict_path():
    """用户词典路径：core\\userdict.txt（jieba 用户词典格式）。"""
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "userdict.txt")


def _userdict_words(path=None):
    """读用户词典，返回词列表（长的优先）。

    ★ 为什么退路也要用它：jieba 默认不认识专有名词（"金铲铲" 会被切成
      "金铲"+"铲"），用户在词典里补上就是希望它**整体**算一个词。
      jieba 缺席时如果退成单字，词典就白写了 —— 切碎了照样搜不到。
    """
    p = path or _udict_path()
    try:
        st = os.stat(p)
        key = (int(st.st_mtime), st.st_size)
    except OSError:
        return []
    if _UDICT["key"] == key:
        return _UDICT["words"]
    words = []
    try:
        with io.open(p, "r", encoding="utf-8-sig") as f:
            for line in f:
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                # jieba 用户词典格式：词 [词频] [词性]；只取第一个字段
                w = s.split()[0].strip()
                if w:
                    words.append(w)
    except (OSError, UnicodeDecodeError):
        words = []
    words.sort(key=len, reverse=True)      # 长的优先，免得短词先吃掉长词
    _UDICT["key"] = key
    _UDICT["words"] = words
    return words


def _split_lead_closers(text):
    """把词首标点与正文拆开：('”', '那') / ('《', '神农本草经》')。"""
    i = 0
    while i < len(text) and text[i] in _LEAD_CLOSERS:
        i += 1
    return text[:i], text[i:]


def _cut_cjk_fallback(s, words):
    """没有 jieba 时的退路：按用户词典最长匹配切，其余按单字。

    ★ 切分前后拼回来必须完全相等：少字、多字都会让转录对不上原音。
    """
    if not words:
        return list(s)
    by_first = {}
    for w in words:
        by_first.setdefault(w[0], []).append(w)
    out, i, n = [], 0, len(s)
    while i < n:
        hit = None
        for w in by_first.get(s[i], ()):
            if s.startswith(w, i):
                hit = w
                break
        if hit:
            out.append(hit)
            i += len(hit)
        else:
            out.append(s[i])
            i += 1
    return out


def _reload_userdict(mod):
    """用户词典改了要能生效。

    ★ jieba 启动时 load 一次就不再管了：用户事后往词典里加的专有名词
      （游戏名、人名、产品名）会被永远切碎，搜索搜不到。
      词典文件变了就重新 load —— load 是"加词"，用户删掉的词不会消失
      （jieba 不支持删词），可以接受。
    """
    p = _udict_path()
    try:
        st = os.stat(p)
        key = (int(st.st_mtime), st.st_size)
    except OSError:
        return
    if _JIEBA.get("udict") == key:
        return
    try:
        # 传文件对象：jieba 对路径入参会自己 open() 且不关闭，会泄漏句柄并锁住词典文件。
        with open(p, "rb") as f:
            mod.load_userdict(f)
    except Exception:
        return
    _JIEBA["udict"] = key


def _cut_cjk(s):
    """把一段连续中文切成词。

    首选 jieba（真词切分）；jieba 缺席时退到"用户词典最长匹配"：
    词典里的专有名词整体保留，其余按单字 —— 搜索不如 jieba 准，
    但至少不会把用户明确登记过的词切碎。
    """
    if not _JIEBA["tried"]:
        _JIEBA["tried"] = True
        try:
            import logging

            import jieba
            jieba.setLogLevel(logging.WARNING)   # 别在 pythonw 里吐 "Building prefix dict"
            jieba.initialize()                   # 首次加载词典约 0.5~1 秒，预热掉
            _JIEBA["mod"] = jieba
        except Exception:
            _JIEBA["mod"] = None
    mod = _JIEBA["mod"]
    if mod is None:
        return _cut_cjk_fallback(s, _userdict_words())
    _reload_userdict(mod)
    return [w for w in mod.cut(s) if w.strip()]


def split_tokens(text):
    """把一段文本切成"词"：中文按词（jieba），连续 ASCII 字母/数字算一个，
    标点粘到前一个词上。

    ★ 为什么按词而不是按字（v2.1.0 改）：
      Resolve 转录面板的搜索是【按 word 匹配】的 —— word 之间视为有分隔。
      切成单字时「晚上」在 Resolve 眼里是两个词，必须输入「晚 上」才能
      搜到（字幕管理那条路是纯文本，不受影响，于是两边行为不一致）。
      按词切之后搜「晚上」即可命中。

    ★ 代价：Resolve 的 charsPerLine 只能在词边界折行，粒度从"任意字"变成
      "词边界"。14 字/行会浮动到 12~16 字。这是搜索可用的必要代价 ——
      相比"每次搜台词都要手动加空格"，这点浮动可以接受。
    """
    if not text:
        return []

    out = []
    buf_ascii = ""
    buf_cjk = ""
    prefix = ""                      # 开头的前导标点/引号（要并进第一个词）
    pending = []                     # 还没挂到词上的空白（英文/中英混排的词间隔）

    def take_space():
        sp = "".join(pending)
        del pending[:]
        return sp

    def take_prefix_space():
        nonlocal prefix
        sp = take_space()
        if prefix:
            s = prefix + sp
            prefix = ""
            return s
        return sp

    def flush_cjk():
        nonlocal buf_cjk
        if buf_cjk:
            chunks = _cut_cjk(buf_cjk)
            buf_cjk = ""
            if chunks:
                chunks[0] = take_prefix_space() + chunks[0]
                out.extend(chunks)

    def flush_ascii():
        nonlocal buf_ascii
        if buf_ascii:
            out.append(take_prefix_space() + buf_ascii)
            buf_ascii = ""

    role = len(text)
    for idx, ch in enumerate(text):
        nxt = text[idx + 1] if idx + 1 < role else ""
        # 英文撇号（don't / it's / l'homme）是词内字符，不能当标点把词拆开
        if (ch in ("'", "\u2019") and buf_ascii and nxt
                and nxt.isascii() and nxt.isalnum()):
            buf_ascii += ch
        elif (ch.isascii() and (ch.isalnum() or ch in "_+-.")
              and not (ch == "." and not (buf_ascii and nxt
                                           and nxt.isascii() and nxt.isalnum()))):
            flush_cjk()
            buf_ascii += ch
        elif ch.isspace():
            flush_cjk()
            flush_ascii()
            pending.append(ch)
        elif ch in _PUNCT:
            # ★ 标点粘到前一个词上：单独一个"。"当 word 会被 Resolve 拒收
            flush_cjk()
            flush_ascii()
            sp = take_space()
            if out:
                out[-1] += sp + ch
            else:
                # 开头的前导标点/引号先攒着，等第一个词出来并进去
                prefix += sp + ch
        else:
            flush_ascii()
            buf_cjk += ch
    flush_cjk()
    flush_ascii()
    if pending and out:
        out[-1] += "".join(pending)
    elif prefix:
        # 整段只有标点/引号：没有下一个词可并时整串保底保留一个词
        out.append(prefix + "".join(pending))
    return out


def _tokens_with_times(sf, ef, text):
    """把一条字幕按字数比例切给它的词块，返回 [(起, 止, 词)]。"""
    toks = split_tokens(text)
    if not toks:
        return [(sf, ef, text)]
    # 帧数比词还少：再切下去只能让时间倒挂，干脆整条当一个词
    if ef - sf < len(toks):
        return [(sf, ef, text)]
    total = sum(len(t) for t in toks) or 1
    span = max(len(toks), ef - sf)
    out, cur = [], sf
    for i, t in enumerate(toks):
        if i == len(toks) - 1:
            end = ef
        else:
            end = cur + max(1, int(round(span * len(t) / total)))
            end = min(end, ef - (len(toks) - 1 - i))
        if end <= cur:
            end = cur + 1
        out.append((cur, end, t))
        cur = end
    return out


# ★ 2026-12-30 修正：Resolve 的官方 SetTranscription API 转内部词流时，只会给
#   「停顿 ≥ 1 秒」的段间空隙写换行标记，相邻短段（间隙 <1 秒）会被它合并；
#   但我们直注内部词流时，只要在每段之间写两个 '\n' 词元，相邻短段就能
#   独立保留。分段规则按用户要求保持为「停顿 ≥ 1 秒才换段」，不按字数或句末
#   标点切分（否则转录编辑页会变成一段话一排、段数过多）。
RESOLVE_SEG_GAP_SEC = 1.0


_DOC_LANGS = {
    "chinese": "zh-CN", "mandarin": "zh-CN", "zh": "zh-CN", "zh-cn": "zh-CN",
    "zh-hans": "zh-CN", "中文": "zh-CN", "普通话": "zh-CN", "国语": "zh-CN",
    "cantonese": "zh-HK", "yue": "zh-HK", "zh-hk": "zh-HK", "粤语": "zh-HK",
    "zh-hant": "zh-TW", "zh-tw": "zh-TW",
    "english": "en-US", "en": "en-US", "en-us": "en-US", "en-gb": "en-GB",
    "英文": "en-US", "英语": "en-US",
    "japanese": "ja-JP", "ja": "ja-JP", "日语": "ja-JP",
    "korean": "ko-KR", "ko": "ko-KR", "韩语": "ko-KR",
    "french": "fr-FR", "fr": "fr-FR", "german": "de-DE", "de": "de-DE",
    "spanish": "es-ES", "es": "es-ES", "russian": "ru-RU", "ru": "ru-RU",
    "portuguese": "pt-BR", "pt": "pt-BR", "italian": "it-IT", "it": "it-IT",
    "arabic": "ar-SA", "ar": "ar-SA", "turkish": "tr-TR", "tr": "tr-TR",
    "vietnamese": "vi-VN", "vi": "vi-VN", "thai": "th-TH", "th": "th-TH",
    "indonesian": "id-ID", "id": "id-ID", "hindi": "hi-IN", "hi": "hi-IN",
    "dutch": "nl-NL", "nl": "nl-NL", "polish": "pl-PL", "pl": "pl-PL",
}
_AUTO_LANGS = {"auto", "自动", "自动识别", "自动检测"}


def doc_language(lang, default="zh-CN"):
    """把 asr_lang / Qwen 语言名规范成 Resolve 转录 doc 的 BCP-47 写法。

    文件夹模式写出的 doc 以前一律标 zh-CN，即使用户把识别语言设成 English
    也一样；Resolve 读回后语言元数据与正文不符。认不出的值回 default
    （不抛异常；Auto/空也回 default）。
    """
    s = str(lang or "").strip()
    if not s:
        return default
    low = s.lower().replace("_", "-")
    if low in _AUTO_LANGS:
        return default
    if low in _DOC_LANGS:
        return _DOC_LANGS[low]
    if re.match(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})?$", s):
        parts = s.split("-")
        if len(parts) == 2:
            tail = parts[1].upper() if len(parts[1]) == 2 and parts[1].isalpha() else parts[1]
            return parts[0].lower() + "-" + tail
        return s.lower()
    return default


def build_doc(cues, fps, gap=RESOLVE_SEG_GAP_SEC, language="zh-CN",
              tokenize=True, strip_punct=False, base_frame=0, drop_frame=False):
    """[(起始帧, 结束帧, 文本)] → SetTranscription 要的 dict。

    ★ 换段规则：只在相邻语块停顿 ≥ gap（默认 1 秒）时换段；不按字数或句末
      标点切分。配合 daemon._inject_ops_from_doc 在相邻段之间写两个 '\n'
      词元，Resolve 读回时按停顿分段保留。

    ★ base_frame：写进时间码时加的源时间基准（素材 Start TC 的帧号）。
      cues 本身仍是文件 0 帧基准；Start TC 为 00:00:00:00 时等于 0，行为不变。
      Resolve 读回/官方转录都是 Start TC 基准，所以非零 Start TC 必须传它。
    """
    groups, cur = [], []
    for sf, ef, text in cues:
        if cur and (sf - cur[-1][1]) / fps >= gap:
            groups.append(cur)
            cur = []
        cur.append((sf, ef, text))
    if cur:
        groups.append(cur)

    segs = []
    prev_end = -1
    for g in groups:
        words = []
        for sf, ef, text in g:
            if sf < prev_end:
                sf = prev_end
            if ef <= sf:
                ef = sf + 1
            if tokenize:
                for s2, e2, t2 in _tokens_with_times(sf, ef, text):
                    lvl = punct_level(t2)
                    if strip_punct:
                        t2 = strip_punctuation(t2)
                        if not t2.strip():
                            # 只剩标点/空白：整词丢掉，时间轴不受影响；标点等级并回前一个词
                            if lvl:
                                if words:
                                    words[-1]["p"] = max(words[-1].get("p", 0), lvl)
                                elif segs and segs[-1].get("words"):
                                    pw = segs[-1]["words"][-1]
                                    pw["p"] = max(pw.get("p", 0), lvl)
                            continue
                    else:
                        lead, rest = _split_lead_closers(t2)
                        if lead and rest:
                            if words:
                                words[-1]["text"] += lead
                                t2 = rest
                            elif segs and segs[-1].get("words"):
                                pw = segs[-1]["words"][-1]
                                pw["text"] += lead
                                segs[-1]["text"] = "".join(w["text"] for w in segs[-1]["words"])
                                t2 = rest
                        elif lead and words:
                            # 整词只有关引号/句读：并进前一个词，丢弃空 token
                            words[-1]["text"] += lead
                            pl = punct_level(lead)
                            if pl:
                                words[-1]["p"] = max(words[-1].get("p", 0), pl)
                            continue
                        lvl = punct_level(t2)
                    if s2 < prev_end:
                        s2 = prev_end
                    if e2 <= s2:
                        e2 = s2 + 1
                    words.append({"start": fmt_tc(s2 + base_frame, fps, drop_frame),
                                  "end": fmt_tc(e2 + base_frame, fps, drop_frame),
                                  "text": t2, "p": lvl})
                    prev_end = e2
            else:
                wt = strip_punctuation(text) if strip_punct else text
                if not wt.strip():
                    continue
                words.append({"start": fmt_tc(sf + base_frame, fps, drop_frame),
                              "end": fmt_tc(ef + base_frame, fps, drop_frame),
                              "text": wt, "p": punct_level(text)})
                prev_end = ef
        if not words:
            continue
        segs.append({
            "start": words[0]["start"],
            "end": words[-1]["end"],
            "text": "".join(w["text"] for w in words),
            "words": words,
        })
    return {"language": language, "segments": segs}


def validate(doc, fps, drop_frame=None):
    """按官方「Setting a Transcription」(21.2.2) 契约自检。返回问题列表。

    契约要点：
      · segments 非空；每段 words 非空；每个 word 必须有非空 text；
      · word 的 start/end 可省略（Resolve 会在前后已知时间之间插值；整段
        都没时间就在段起止内均分）——省略时不做时长检查，但不能乱序；
      · 每段必须有 start/end，除非首词有 start 且末词有 end；
      · 段与段、段内词都必须升序且不重叠；
      · language / speaker 可省略；静音词 "(...)" 允许。
    """
    issues = []
    segs = (doc or {}).get("segments") or []
    if not segs:
        return ["segments 为空"]

    def _opt_frame(val):
        """(是否有值, 帧号)。缺失/空串 = 省略；非法字符串返回 (True, None)。"""
        if val is None or (isinstance(val, str) and not val.strip()):
            return False, None
        return True, tc_to_frame(val, fps, drop_frame=drop_frame)

    prev_word_end = -1
    prev_seg_end = -1
    for i, sg in enumerate(segs):
        if not str(sg.get("text") or "").strip():
            issues.append("第 %d 段 text 为空" % (i + 1))
        ws = sg.get("words") or []
        if not ws:
            issues.append("第 %d 段没有 words" % (i + 1))
            continue
        for w in ws:
            if not str(w.get("text") or "").strip():
                issues.append("第 %d 段有空 word" % (i + 1))
        has_s, sf = _opt_frame(sg.get("start"))
        has_e, ef = _opt_frame(sg.get("end"))
        if (has_s and sf is None) or (has_e and ef is None):
            issues.append("第 %d 段起止时间码非法" % (i + 1))
        if not has_s:
            w_has, wf = _opt_frame(ws[0].get("start"))
            if not (w_has and wf is not None):
                issues.append("第 %d 段缺少 start（首词也没有 start）" % (i + 1))
            else:
                sf = wf
        if not has_e:
            w_has, wf = _opt_frame(ws[-1].get("end"))
            if not (w_has and wf is not None):
                issues.append("第 %d 段缺少 end（末词也没有 end）" % (i + 1))
            else:
                ef = wf
        if sf is not None and ef is not None:
            if ef < sf:
                issues.append("第 %d 段时长非法（end 早于 start）" % (i + 1))
            if sf < prev_seg_end:
                issues.append("第 %d 段与前一段重叠/倒退" % (i + 1))
            prev_seg_end = max(prev_seg_end, ef)
        elif sf is not None:
            if sf < prev_seg_end:
                issues.append("第 %d 段与前一段重叠/倒退" % (i + 1))
            prev_seg_end = max(prev_seg_end, sf)
        # ★ 官方自己会产出 start==end 的零时长段（段内词也全是零时长），
        #   Resolve 接受这种形状；chain_align 对这类段原样保留，校验时不能
        #   把「官方原样保留的零时长词」当成我们的非法输出拒掉。
        zero_span = (sf is not None and ef is not None and ef <= sf)
        for w in ws:
            w_has_s, f0 = _opt_frame(w.get("start"))
            w_has_e, f1 = _opt_frame(w.get("end"))
            if (w_has_s and f0 is None) or (w_has_e and f1 is None):
                issues.append("第 %d 段时间码非法" % (i + 1))
                continue
            if f0 is not None and f1 is not None:
                if f1 <= f0 and not (zero_span and f0 == f1):
                    issues.append("第 %d 段 word 时长非正" % (i + 1))
                if f0 < prev_word_end:
                    issues.append("第 %d 段 word 与前一个重叠/倒退" % (i + 1))
                prev_word_end = max(prev_word_end, f1)
            elif f0 is not None:
                if f0 < prev_word_end:
                    issues.append("第 %d 段 word 与前一个重叠/倒退" % (i + 1))
                prev_word_end = max(prev_word_end, f0)
            elif f1 is not None:
                if f1 < prev_word_end:
                    issues.append("第 %d 段 word 与前一个重叠/倒退" % (i + 1))
                prev_word_end = max(prev_word_end, f1)
    return issues




# ── 结构衰减度量（#6）────────────────────────────────────────────────


# ── 写入 Resolve ────────────────────────────────────────────────────


