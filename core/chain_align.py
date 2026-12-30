# -*- coding: utf-8 -*-
"""转录/字幕文本小工具：时间码换算、正文去句号、非语音占位判定。"""
import re
import sys
import os

try:
    import tctime as _TC
except ImportError:            # 被单独拷走时补 core 目录
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import tctime as _TC


def tc2s(tc, fps):
    """HH:MM:SS:FF / HH:MM:SS;FF → 真实秒数。"""
    fr = _TC.tc_to_frame(tc, fps, drop_frame=None)
    if fr is None:
        # 保持旧调用方的异常类型（解析失败会让上层 catch Exception）
        h, m, s, f = (int(x) for x in str(tc).split(":"))
        return h * 3600 + m * 60 + s + f / float(max(1, int(round(fps))))
    return _TC.frame_to_seconds(fr, fps)


def strip_punct(text):
    """去掉标点与空白。用 unicodedata 分类，不维护字符表。"""
    import unicodedata
    return "".join(ch for ch in text
                   if not unicodedata.category(ch).startswith("P")
                   and not ch.isspace())


# 正文标点策略：只去句号（中文句号 / 英文句点），其余标点与空白保留。
DROP_PUNCT = set("。.")


def _keep_body_char(text, i, ch):
    """正文该不该保留这个字符：去句号，但保留英文/数字里的点号（3.5、v1.2）。"""
    if ch in DROP_PUNCT:
        if (ch == "." and 0 < i < len(text) - 1
                and text[i - 1].isdigit() and text[i + 1].isdigit()):
            return True
        return False
    return True


def clean_out(text):
    """正文清洗：去句号（保留小数点/版本号里的点），保留空白与其余标点。"""
    s = text or ""
    return "".join(ch for i, ch in enumerate(s)
                   if _keep_body_char(s, i, ch))


_MARK_BRACKET = re.compile(r"[\(（\[\【｛{][^\)）\]\】｝}]{0,60}[\)）\]\】｝}]")
_MUSIC_SYMBOLS = "♪♫♬♩"


def is_placeholder(text):
    """整段只有非语音标记（静音 / 音乐 / 外语演唱 …）。"""
    t = (text or "").strip()
    if not t:
        return True
    rest = _MARK_BRACKET.sub("", t)
    for ch in _MUSIC_SYMBOLS:
        rest = rest.replace(ch, "")
    return strip_punct(rest) == ""
