# -*- coding: utf-8 -*-
"""AsrDirect 可重复自测。

运行（项目自带运行时）：
    runtime/python.exe -B -X utf8 tests/selftest.py
"""
import gc
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import warnings

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
CORE = os.path.join(ROOT, "core")
if CORE not in sys.path:
    sys.path.insert(0, CORE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import asr_engine
import daemon
import direct_inject
import install as inst
import statefile
import tctime
import textfix
import transcription as TR

_SRC_CACHE = {}


def read_source(*parts):
    """读取源码文本并按路径缓存（同一测试进程内源码不变）。"""
    path = os.path.join(*parts)
    if path not in _SRC_CACHE:
        with open(path, "r", encoding="utf-8") as f:
            _SRC_CACHE[path] = f.read()
    return _SRC_CACHE[path]


def read_core(name):
    return read_source(CORE, name)


def read_root(*parts):
    return read_source(ROOT, *parts)


class TempDirCase(unittest.TestCase):
    """带临时目录与属性/环境变量恢复的测试基类，失败时也能自动清理。"""

    def make_tmp(self, prefix="asrdirect_"):
        d = tempfile.mkdtemp(prefix=prefix)
        self.addCleanup(shutil.rmtree, d, True)
        return d

    def patch(self, obj, name, value):
        old = getattr(obj, name)
        setattr(obj, name, value)
        self.addCleanup(setattr, obj, name, old)
        return old

    def patch_list(self, lst, value):
        old = list(lst)
        lst[:] = value
        self.addCleanup(lambda: lst.__setitem__(slice(None), old))
        return old

    @staticmethod
    def _write_json(path, obj):
        with open(path, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)

    def patch_env(self, key, value):
        old = os.environ.get(key)
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
        self.addCleanup(self._restore_env, key, old)
        return old

    @staticmethod
    def _restore_env(key, old):
        if old is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = old


class TctimeTest(unittest.TestCase):
    def test_df_ndf_roundtrip(self):
        cases = [(23.976, False), (24.0, False), (25.0, False),
                 (29.97, False), (29.97, True), (30.0, False),
                 (50.0, False), (59.94, False), (59.94, True), (60.0, False)]
        frames = [0, 1, 23, 24, 29, 30, 47, 100, 1799, 1800,
                  3600 * 30 + 7, 123456]
        for fps, df in cases:
            for fr in frames:
                tc = tctime.frame_to_tc(fr, fps, drop_frame=df)
                back = tctime.tc_to_frame(tc, fps, drop_frame=df)
                self.assertEqual(back, fr, (fps, df, fr, tc))

    def test_is_df_tc(self):
        tc_df = tctime.frame_to_tc(30, 29.97, drop_frame=True)
        tc_ndf = tctime.frame_to_tc(30, 29.97, drop_frame=False)
        self.assertTrue(tctime.is_df_tc(tc_df))
        self.assertFalse(tctime.is_df_tc(tc_ndf))


class SplitTokensTest(unittest.TestCase):
    def test_leading_punct_merged_into_next_word(self):
        samples = [
            "。你好",
            "，开头标点",
            "“你好”，世界！",
            "（注意）今天 15:30 开始",
            "'Hello' world",
            "“测试” abc_def",
            "你好...",
            "  “前导空格”",
        ]
        for s in samples:
            toks = TR.split_tokens(s)
            self.assertEqual("".join(toks), s, (s, toks))
            for tok in toks:
                self.assertFalse(all(ch in TR._PUNCT for ch in tok), (s, toks))
        toks = TR.split_tokens("“你好”，世界！")
        self.assertTrue(toks[0].startswith("“"), toks)
        self.assertNotEqual(toks[0].strip(), "“")
        # 整段只有标点的极端输入：不丢字
        for s in ["。", "“...”"]:
            self.assertEqual("".join(TR.split_tokens(s)), s)


class BuildDocTest(unittest.TestCase):
    def test_build_doc_and_validate(self):
        cues = [(0, 30, "你好。"), (60, 90, "世界！")]
        doc = TR.build_doc(cues, 30.0, strip_punct=False, language="zh-CN")
        self.assertEqual(TR.validate(doc, 30.0), [])
        self.assertEqual(len(doc["segments"]), 2)
        self.assertEqual("".join(w["text"] for w in doc["segments"][0]["words"]),
                         "你好。")
        doc2 = TR.build_doc([(0, 30, "“你好”，世界！")], 30.0,
                            strip_punct=False, language="zh-CN")
        self.assertEqual(TR.validate(doc2, 30.0), [])
        self.assertTrue(doc2["segments"][0]["words"][0]["text"].startswith("“"))
        doc3 = TR.build_doc([(0, 30, "“你好”，世界！")], 30.0,
                            strip_punct=True, language="zh-CN")
        self.assertEqual(TR.validate(doc3, 30.0), [])
        joined3 = "".join(w["text"] for w in doc3["segments"][0]["words"])
        self.assertEqual(joined3, "你好世界")

    def test_build_doc_keeps_punct_levels_when_stripping(self):
        # 2026-12-30（自然断句方案 B）：去除标点后，每词仍带 p 等级（2 句末 / 1 分句 / 0 无）
        doc = TR.build_doc([(0, 30, "我有一个太阳，还有一个月亮。")], 30.0,
                           strip_punct=True, language="zh-CN")
        self.assertEqual(TR.validate(doc, 30.0), [])
        ws = doc["segments"][0]["words"]
        self.assertEqual("".join(w["text"] for w in ws), "我有一个太阳还有一个月亮")
        self.assertTrue(all("p" in w for w in ws))
        self.assertEqual([w["text"] for w in ws if w["p"] == 1][-1], "太阳")
        self.assertEqual(ws[-1]["text"], "月亮")
        self.assertEqual(ws[-1]["p"], 2)
        self.assertFalse(any(w["p"] == 2 for w in ws[:-1]))
        # 官方 API 副本不含内部辅助键 p，但文本/时间码不变
        clean = TR.without_word_aux(doc)
        self.assertTrue(all("p" not in w for w in clean["segments"][0]["words"]))
        self.assertEqual(TR.validate(clean, 30.0), [])
        # 保留标点模式同样记录等级
        doc2 = TR.build_doc([(0, 30, "“你好”，世界！")], 30.0,
                            strip_punct=False, language="zh-CN")
        ws2 = doc2["segments"][0]["words"]
        self.assertEqual(ws2[-1]["p"], 2)
        self.assertTrue(any(w["p"] == 1 for w in ws2))

    def test_lead_closing_quote_never_starts_word(self):
        # ASR 块首的关引号/句读不能成为词的第一个字符（否则 Resolve 生成字幕会把该词重复到段尾）
        cues = [(0, 30, "对不对？"), (30, 60, "”那我们是怎么消耗的呢？"),
                (60, 90, "。然后呢"), (300, 330, "”然后呢")]
        doc = TR.build_doc(cues, 30.0, strip_punct=False)
        self.assertEqual(TR.validate(doc, 30.0), [])
        allw = [w["text"] for sg in doc["segments"] for w in sg["words"]]
        self.assertEqual("".join(allw), "对不对？”那我们是怎么消耗的呢？。然后呢”然后呢")
        for w in allw:
            self.assertNotIn(w[:1], TR._LEAD_CLOSERS, allw)
        # 分段规则：只在停顿 ≥1 秒处换段（前 3 块连续、第 4 块隔 7 秒）→ 共 2 段；
        # 跨段边界把词首关引号/句读归到上一段词尾，下一段仍从干净词开始
        self.assertEqual(len(doc["segments"]), 2)
        self.assertEqual(doc["segments"][0]["words"][2]["text"], "对？”")
        self.assertEqual(doc["segments"][0]["words"][-1]["text"], "呢”")
        self.assertEqual(doc["segments"][1]["words"][0]["text"], "然后")
        self.assertEqual(doc["segments"][1]["words"][-1]["text"], "呢")

    def test_any_lead_punct_never_starts_word(self):
        # 不止关引号：书名号/开引号等任何词首标点都会触发 Resolve 字幕重复
        cues = [(0, 30, "比如说。"), (30, 60, "《神农本草经》因为时间关系"),
                (60, 90, "“叫什么呢")]
        doc = TR.build_doc(cues, 30.0, strip_punct=False)
        self.assertEqual(TR.validate(doc, 30.0), [])
        allw = [w["text"] for sg in doc["segments"] for w in sg["words"]]
        self.assertEqual("".join(allw), "比如说。《神农本草经》因为时间关系“叫什么呢")
        for w in allw:
            self.assertNotIn(w[:1], TR._PUNCT, allw)


class TextfixTest(unittest.TestCase):
    def test_dict_apply_and_groups(self):
        rules = textfix.parse("""错字甲 = 正字甲
错字乙 =
""", "")
        out, tally = textfix.apply_blocks([(1, 2, "买错字甲")], rules)
        self.assertEqual(out[0][0], 1)
        self.assertEqual(out[0][1], 2)
        self.assertEqual(out[0][2], "买正字甲")
        self.assertIn(("错字甲", "正字甲"), tally)

        text = """[默认]
甲 = 乙
[政务]
丙 = 丁
"""
        rules_on = textfix.parse(text, "", groups=["政务"])
        out_on, _ = textfix.apply_blocks([(0, 1, "甲丙")], rules_on)
        self.assertEqual(out_on[0][2], "乙丁")
        rules_off = textfix.parse(text, "", groups=["不存在的组"])
        out_off, _ = textfix.apply_blocks([(0, 1, "甲丙")], rules_off)
        self.assertEqual(out_off[0][2], "乙丙")
        self.assertEqual(textfix.sig(os.path.join(ROOT, "不存在的词典.txt")), "d0")


class StatefileTest(TempDirCase):
    def setUp(self):
        self.tmp = self.make_tmp("asrdirect_state_")
        self.patch(statefile, "STATE_DIR", os.path.join(self.tmp, "state"))
        self.media = os.path.join(self.tmp, "a.mp3")
        with open(self.media, "wb") as f:
            f.write(b"abc")

    def test_head_and_atomic_save(self):
        tr = {"segments": [{"start": "00:00:00:00", "end": "00:00:01:00",
                            "words": [{"text": "你好"}, {"text": chr(10)},
                                      {"text": "(...)"}, {"text": "世界"}]}]}
        self.assertEqual(statefile.head(tr), "你好世界")
        ok = statefile.save(self.media, "fp1", 1, "sig1", job_seq=3,
                            struct_value=statefile.struct(tr), tr=tr)
        self.assertTrue(ok)
        d = statefile.load(self.media)
        self.assertEqual(d["head"], "你好世界")
        self.assertEqual(d["job_seq"], 3)
        leftovers = [n for n in os.listdir(statefile.STATE_DIR)
                     if n.endswith(".tmp")]
        self.assertEqual(leftovers, [])
        # EMPTY 状态不保留旧 head
        statefile.save(self.media, "EMPTY", 0, "sig1", head_value="旧开头")
        self.assertEqual(statefile.load(self.media)["head"], "")

    def test_corrupt_state_file_is_ignored(self):
        os.makedirs(statefile.STATE_DIR, exist_ok=True)
        p = statefile.state_path(self.media)
        for bad in ("[1, 2]", "{not json", "\"str\""):
            with open(p, "w", encoding="utf-8") as f:
                f.write(bad)
            self.assertIsNone(statefile.load(self.media))
            ok = statefile.save(self.media, "fp", 1, "sig", head_value="h")
            self.assertTrue(ok)
            self.assertEqual(statefile.load(self.media)["head"], "h")


class WaitGetTest(TempDirCase):
    def setUp(self):
        self.tmp = self.make_tmp("asrdirect_wait_")
        self.patch(direct_inject, "STATE_FILE",
                   os.path.join(self.tmp, "direct.state.json"))
        self.patch_list(direct_inject._LAST_STATE, [{}])

    def _write(self, obj):
        with open(direct_inject.STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)

    def test_wait_get_uses_real_first_word(self):
        self._write({"getLog": [
            {"seq": 1, "flag": 0, "blob": "0xold", "size": 1,
             "first": ["(...)"], "real": []},
            {"seq": 2, "flag": 0, "blob": "0xabc", "size": 2,
             "first": ["(...)", chr(10), "西双版纳"],
             "real": ["西双版纳"]},
        ]})
        self.assertEqual(direct_inject.wait_get(1, "西双版纳", timeout=0.05),
                         "0xabc")
        self.assertIsNone(direct_inject.wait_get(2, "西双版纳", timeout=0.05))
        self.assertIsNone(direct_inject.wait_get(1, chr(10), timeout=0.05))

    def test_wait_get_legacy_first_fallback(self):
        self._write({"getLog": [
            {"seq": 5, "flag": 0, "blob": "0xlegacy", "size": 1,
             "first": ["你好"]},
        ]})
        self.assertEqual(direct_inject.wait_get(4, "你好", timeout=0.05),
                         "0xlegacy")

    def test_wait_get_accepts_reset_seq_after_hook_reload(self):
        # 2026-12-30 16:00：Resolve 重启后钩子 seq 从 1 重新计数，state.seq 也回落到 2；
        # 守护仍拿旧会话的 after_seq=12 来等，必须能命中新会话条目，且绝不能返回旧条目。
        self._write({"seq": 2, "getLog": [
            {"seq": 11, "flag": 0, "blob": "0xold11", "size": 8,
             "first": ["旧词"]},
            {"seq": 12, "flag": 0, "blob": "0xold12", "size": 8,
             "first": ["旧词"]},
            {"seq": 1, "flag": 0, "blob": "0xnew1", "size": 0,
             "first": []},
            {"seq": 2, "flag": 0, "blob": "0xnew2", "size": 0,
             "first": []},
        ]})
        self.assertEqual(direct_inject.wait_get(12, timeout=0.05), "0xnew2")
        self.assertIsNone(direct_inject.wait_get(12, "旧词", timeout=0.05))

    def test_wait_get_reset_seq_ignores_old_session_entries(self):
        # 新会话只有 seq=1 一条，旧会话条目序号更大也必须被切掉。
        self._write({"seq": 1, "getLog": [
            {"seq": 30, "flag": 0, "blob": "0xold30", "size": 8,
             "first": ["旧词"]},
            {"seq": 1, "flag": 0, "blob": "0xnew1", "size": 0,
             "first": []},
        ]})
        self.assertEqual(direct_inject.wait_get(30, timeout=0.05), "0xnew1")
        self.assertIsNone(direct_inject.wait_get(30, "旧词", timeout=0.05))


class DirectInjectTest(TempDirCase):
    def assert_source_tokens(self, src, tokens, absent=()):
        for token in tokens:
            self.assertIn(token, src)
        for token in absent:
            self.assertNotIn(token, src)

    def test_drop_words_file_cleans_current_and_old(self):
        tmp = self.make_tmp("asrdirect_inj_")
        inj_dir = os.path.join(tmp, "inject_words")
        self.patch(direct_inject, "INJ_DIR", inj_dir)
        os.makedirs(inj_dir)
        cur = os.path.join(inj_dir, "cur.bin")
        old = os.path.join(inj_dir, "old.bin")
        keep = os.path.join(inj_dir, "keep.bin")
        for p in (cur, old, keep):
            with open(p, "wb") as f:
                f.write(b"x")
        past = time.time() - 7200
        os.utime(old, (past, past))
        direct_inject._drop_words_file(cur)
        self.assertFalse(os.path.exists(cur))
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(keep))

    def test_hook_syncs_existing_timeline_copy_after_inject(self):
        self.assert_source_tokens(
            read_core("direct_hook.js"),
            ("function syncTimelines", "SetSegmentsFn(tb, tr.cont, 1)",
             "tlSync: out.tlSync", "args[1] = tr1.cont"))

    def test_hook_build_gate_checks_vtable_at_runtime(self):
        self.assert_source_tokens(
            read_core("direct_hook.js"),
            ("base.add(0x7d22848).readPointer()", "modSize"),
            absent=("[0x7d22848, 'b064f74101000000",))

    def test_push_progress_clamps_dedupes_and_writes_cmd(self):
        writes = []
        self.patch(direct_inject, "running_pid", lambda: 1234)
        self.patch(direct_inject, "_write_cmd", lambda rec: writes.append(dict(rec)))
        self.patch(direct_inject, "_cmd_pending_rpc", lambda: False)
        self.patch_list(direct_inject._LAST_PROG, [0.0, None])
        self.assertFalse(direct_inject.push_progress("bad"))
        self.assertEqual(writes, [])
        self.assertTrue(direct_inject.push_progress(150, "hi"))
        self.assertEqual(writes[-1]["action"], "progress")
        self.assertEqual(writes[-1]["pct"], 100)
        self.assertEqual(writes[-1]["label"], "hi")
        self.assertTrue(direct_inject.push_progress(42, min_interval=0.0))
        self.assertEqual(writes[-1]["pct"], 42)
        # 同值 2 秒内去重（含 -1/100）
        direct_inject._LAST_PROG[:] = [time.time(), 42]
        n = len(writes)
        self.assertFalse(direct_inject.push_progress(42, min_interval=0.0))
        self.assertEqual(len(writes), n)
        # -1 解除接管；负值一律钳成 -1
        direct_inject._LAST_PROG[:] = [time.time(), 42]
        self.assertTrue(direct_inject.push_progress(-5))
        self.assertEqual(writes[-1]["pct"], -1)
        # 无代理进程时不写命令
        direct_inject.running_pid = lambda: 0
        direct_inject._LAST_PROG[:] = [0.0, None]
        n = len(writes)
        self.assertFalse(direct_inject.push_progress(10))
        self.assertEqual(len(writes), n)

    def test_push_progress_yields_to_pending_rpc_and_cmd_pending_detection(self):
        tmp = self.make_tmp("asrdirect_cmd_")
        self.patch(direct_inject, "CMD_FILE", os.path.join(tmp, "direct.cmd.json"))
        self.patch(direct_inject, "STATE_FILE", os.path.join(tmp, "direct.state.json"))
        self.patch_list(direct_inject._LAST_STATE, [{}])
        self.patch(direct_inject, "running_pid", lambda: 1234)
        self.patch_list(direct_inject._LAST_PROG, [0.0, None])
        writes = []
        self.patch(direct_inject, "_write_cmd", lambda rec: writes.append(dict(rec)))
        self._write_json(direct_inject.STATE_FILE, {"lastCmdId": "old-1"})
        # 命令文件不存在 → 不阻塞
        self.assertFalse(direct_inject._cmd_pending_rpc())
        # progress 不算待处理 RPC
        self._write_json(direct_inject.CMD_FILE, {"id": "p-1", "action": "progress"})
        self.assertFalse(direct_inject._cmd_pending_rpc())
        # inject 未被代理消费（lastCmdId 不同）→ 待处理
        self._write_json(direct_inject.CMD_FILE, {"id": "inj-1", "action": "inject"})
        self.assertTrue(direct_inject._cmd_pending_rpc())
        # 代理回执后不再待处理
        self._write_json(direct_inject.STATE_FILE, {"lastCmdId": "inj-1"})
        self.assertFalse(direct_inject._cmd_pending_rpc())
        # 有待处理 RPC 时 progress 让路，不覆盖命令文件
        self._write_json(direct_inject.CMD_FILE, {"id": "inj-2", "action": "inject"})
        self.assertFalse(direct_inject.push_progress(30, "x", min_interval=0.0))
        self.assertEqual(writes, [])
        with open(direct_inject.CMD_FILE, "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f)["id"], "inj-2")
        self.assertFalse(direct_inject._wait_cmd_slot(0.05))
        # 代理吃掉命令后恢复推送进度
        self._write_json(direct_inject.STATE_FILE, {"lastCmdId": "inj-2"})
        self.assertTrue(direct_inject._wait_cmd_slot(0.1))
        self.assertTrue(direct_inject.push_progress(30, "x", min_interval=0.0))
        self.assertEqual(writes[-1]["action"], "progress")

    def test_write_words_bin_layout_and_failure_cleanup(self):
        tmp = self.make_tmp("asrdirect_words_")
        path = os.path.join(tmp, "words.bin")
        words = [{"t": "你好", "s": 0.0, "e": 0.5, "p": 2},
                 ("世界", 0.5, 1.0)]
        direct_inject.write_words_bin(path, words)
        with open(path, "rb") as f:
            raw = f.read()
        # 2026-12-30（方案 B）：WVS2 每词多 1 字节标点等级 p（0/1/2）
        self.assertTrue(raw.startswith(b"WVS2"))
        self.assertEqual(raw[4:8], (2).to_bytes(4, "little"))
        # 8 字节头 + 每词 21 字节固定头（含 1 字节 p）+ utf16le 文本
        expected = 8 + (21 + len("你好".encode("utf-16-le"))) + \
            (21 + len("世界".encode("utf-16-le")))
        self.assertEqual(len(raw), expected)
        # 第一词 p=2、第二词（tuple 无 p）默认 0；紧跟在 u32 nchars 之后
        self.assertEqual(raw[8 + 20], 2)
        self.assertEqual(raw[8 + 21 + len("你好".encode("utf-16-le")) + 20], 0)
        self.assertFalse(os.path.exists(path + ".tmp"))
        # 写入中途抛异常：临时文件被清理，目标文件保持旧内容
        with open(path, "wb") as f:
            f.write(b"OLD")
        with self.assertRaises((TypeError, ValueError)):
            direct_inject.write_words_bin(path, [{"t": "坏", "s": "x", "e": 1}])
        self.assertFalse(os.path.exists(path + ".tmp"))
        with open(path, "rb") as f:
            self.assertEqual(f.read(), b"OLD")

    @staticmethod
    def _parse_wvs(raw):
        """按钩子 readWordsFile 的规则解析 WVS2；返回 (words, truncated_at)。"""
        import struct
        if len(raw) < 8 or raw[:4] not in (b"WVS1", b"WVS2"):
            raise ValueError("bad magic")
        v2 = raw[:4] == b"WVS2"
        hdr = 21 if v2 else 20
        count = struct.unpack_from("<I", raw, 4)[0]
        off, out = 8, []
        for i in range(count):
            if off + hdr > len(raw):
                return out, i
            s, e, n = struct.unpack_from("<ddI", raw, off)
            p = raw[off + 20] if v2 else 0
            off += hdr
            if off + n * 2 > len(raw):
                return out, i
            t = raw[off:off + n * 2].decode("utf-16-le", "surrogatepass")
            off += n * 2
            out.append({"t": t, "s": s, "e": e, "p": p})
        return out, -1

    def test_wvs2_roundtrip_handles_non_bmp_and_truncation(self):
        # T2（2026-12-30）：WVS2 的 nchars 按 UTF-16 码元写（与钩子 string.length 对齐），
        # 非 BMP 字符不能错位；截断文件必须被解析器识别，不得产出错误词表。
        tmp = self.make_tmp("asrdirect_wvs2_")
        path = os.path.join(tmp, "words.bin")
        words = [{"t": "a\U0001F600b", "s": 0.0, "e": 1.0, "p": 1},
                 {"t": "尾", "s": 1.0, "e": 1.5, "p": 2}]
        direct_inject.write_words_bin(path, words)
        raw = open(path, "rb").read()
        got, bad = self._parse_wvs(raw)
        self.assertEqual(bad, -1)
        self.assertEqual([w["t"] for w in got], ["a\U0001F600b", "尾"])
        self.assertEqual([w["p"] for w in got], [1, 2])
        # 头部 nchars 写的是 4 个 UTF-16 码元（a + 2 + b），不是 Python len 的 3
        import struct
        self.assertEqual(struct.unpack_from("<I", raw, 8 + 16)[0], 4)
        # 截断：少 1 字节 → 最后一个词文本不完整，解析应停在该词之前
        got2, bad2 = self._parse_wvs(raw[:-1])
        self.assertEqual(bad2, 1)
        self.assertEqual([w["t"] for w in got2], ["a\U0001F600b"])
        # 截断在头部中间 → 第一词就不可读
        got3, bad3 = self._parse_wvs(raw[:8 + 10])
        self.assertEqual(bad3, 0)
        self.assertEqual(got3, [])

    def test_write_cmd_atomic_replace_and_no_tmp_leftover(self):
        tmp = self.make_tmp("asrdirect_writecmd_")
        cmd_file = os.path.join(tmp, "direct.cmd.json")
        self.patch(direct_inject, "CMD_FILE", cmd_file)
        direct_inject._write_cmd({"id": "c1", "action": "ping"})
        with open(cmd_file, "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"id": "c1", "action": "ping"})
        direct_inject._write_cmd({"id": "c2", "action": "ping"})
        with open(cmd_file, "r", encoding="utf-8") as f:
            self.assertEqual(json.load(f)["id"], "c2")
        self.assertEqual(os.listdir(tmp), ["direct.cmd.json"])

    def test_request_qbarstat_fresh_and_timeout_none(self):
        tmp = self.make_tmp("asrdirect_qstat_")
        cmd_file = os.path.join(tmp, "direct.cmd.json")
        state_file = os.path.join(tmp, "direct.state.json")
        self.patch(direct_inject, "CMD_FILE", cmd_file)
        self.patch(direct_inject, "STATE_FILE", state_file)
        self.patch_list(direct_inject._LAST_STATE, [{}])
        self.patch(direct_inject, "running_pid", lambda: 1234)
        # 旧统计（tag 不同）不能当成本次请求的成功结果
        self._write_json(state_file, {"lastQStat": {"_tag": "old-tag", "qwenPct": 99}})
        self.patch(direct_inject, "_write_cmd", lambda cmd: None)
        self.assertIsNone(direct_inject.request_qbarstat(timeout=0.05))

        # 收到匹配 tag 的回执时返回新统计
        def fake_write(cmd):
            self._write_json(state_file, {"lastQStat": {"_tag": cmd["id"], "qwenPct": 42}})

        self.patch(direct_inject, "_write_cmd", fake_write)
        qs = direct_inject.request_qbarstat(timeout=0.2)
        self.assertIsInstance(qs, dict)
        self.assertEqual(qs.get("qwenPct"), 42)

    def test_prepare_and_register_blob_cleanup_on_failure(self):
        tmp = self.make_tmp("asrdirect_cleanup_")
        inj_dir = os.path.join(tmp, "inject_words")
        os.makedirs(inj_dir)
        cmd_file = os.path.join(tmp, "direct.cmd.json")
        state_file = os.path.join(tmp, "direct.state.json")
        self.patch(direct_inject, "INJ_DIR", inj_dir)
        self.patch(direct_inject, "CMD_FILE", cmd_file)
        self.patch(direct_inject, "STATE_FILE", state_file)
        self.patch_list(direct_inject._LAST_STATE, [{}])
        self._write_json(state_file, {"prepared": {}})
        self.patch(direct_inject, "_wait_cmd_slot", lambda timeout=1.5: True)
        self.patch(direct_inject, "running_pid", lambda: 0)
        words = [{"t": "你好", "s": 0.0, "e": 0.5}]
        with self.assertRaises(RuntimeError):
            direct_inject.prepare_blob("0xabc", words)
        self.assertEqual(os.listdir(inj_dir), [])
        with self.assertRaises(RuntimeError):
            direct_inject.register_blob("0xabc", words)
        self.assertEqual(os.listdir(inj_dir), [])

    def test_status_ignores_stale_state_when_agent_not_running(self):
        tmp = self.make_tmp("asrdirect_status_")
        state_file = os.path.join(tmp, "direct.state.json")
        self.patch(direct_inject, "STATE_FILE", state_file)
        self.patch_list(direct_inject._LAST_STATE, [{}])
        self.patch(direct_inject, "running_pid", lambda: 0)
        self._write_json(state_file, {"attached": True, "hookReady": True,
                                      "prepared": {"0x1": {"id": "x"}}})
        st = direct_inject.status()
        self.assertFalse(st["running"])
        self.assertFalse(st["attached"])
        self.assertFalse(st["hook_ready"])
        self.assertEqual(st["prepared"], 0)

    def test_clear_prepared_waits_for_ack(self):
        tmp = self.make_tmp("asrdirect_clr_")
        cmd_file = os.path.join(tmp, "direct.cmd.json")
        state_file = os.path.join(tmp, "direct.state.json")
        self.patch(direct_inject, "CMD_FILE", cmd_file)
        self.patch(direct_inject, "STATE_FILE", state_file)
        self.patch_list(direct_inject._LAST_STATE, [{}])
        self.patch(direct_inject, "running_pid", lambda: 1234)
        self.patch(direct_inject, "_wait_cmd_slot", lambda timeout=1.5: True)
        self._write_json(state_file, {"lastCmdId": "old"})
        self.patch(direct_inject, "_write_cmd",
                   lambda cmd: self._write_json(cmd_file, cmd))
        self.assertFalse(direct_inject.clear_prepared("0xabc", timeout=0.05))

        def ack_write(cmd):
            self._write_json(cmd_file, cmd)
            self._write_json(state_file, {"lastCmdId": cmd["id"]})

        self.patch(direct_inject, "_write_cmd", ack_write)
        self.assertTrue(direct_inject.clear_prepared("0xabc", timeout=0.2))
        with open(cmd_file, "r", encoding="utf-8") as f:
            rec = json.load(f)
        self.assertEqual(rec["action"], "clearprep")
        self.assertEqual(rec["blob"], "0xabc")

    def test_atomfile_write_atomic_runtime(self):
        node = direct_inject._find_node()
        if not node:
            self.skipTest("node 不可用")
        atom = os.path.join(CORE, "atomfile.js")
        self.assertTrue(os.path.isfile(atom), atom)
        tmp = self.make_tmp("asrdirect_atom_")
        code = (
            "const fs=require('fs'),p=require('path');"
            "const m=require(process.argv[1]);"
            "const dir=process.argv[2];"
            "const a=p.join(dir,'a.json');"
            "if(!m.writeFileAtomic(a,'OK1'))process.exit(2);"
            "if(fs.readFileSync(a,'utf8')!=='OK1')process.exit(3);"
            "const stale=a+'.'+process.pid+'.tmp';"
            "fs.writeFileSync(stale,'OLD');"
            "if(!m.writeFileAtomic(a,'NEW'))process.exit(4);"
            "if(fs.readFileSync(a,'utf8')!=='NEW')process.exit(5);"
            "if(fs.existsSync(stale))process.exit(6);"
            "const d=p.join(dir,'d');fs.mkdirSync(d);"
            "if(m.writeFileAtomic(d,'x'))process.exit(7);"
            "if(fs.existsSync(d+'.'+process.pid+'.tmp'))process.exit(8);"
            "const b=p.join(dir,'b.json');"
            "fs.mkdirSync(b+'.'+process.pid+'.tmp');"
            "if(!m.writeFileAtomic(b,'B'))process.exit(9);"
            "if(fs.readFileSync(b,'utf8')!=='B')process.exit(10);"
            "console.log('ATOM_OK');"
        )
        r = subprocess.run([node, "-e", code, atom, tmp],
                           capture_output=True, timeout=30)
        self.assertEqual(r.returncode, 0,
                         (r.stdout + r.stderr).decode("utf-8", "replace"))

    def test_core_js_files_parse_with_node(self):
        node = direct_inject._find_node()
        if not node:
            self.skipTest("node 不可用")
        code = ("const fs=require('fs'),vm=require('vm'),p=require('path');"
                "for(const f of fs.readdirSync(process.argv[1]).filter(x=>x.endsWith('.js')))"
                "{new vm.Script(fs.readFileSync(p.join(process.argv[1],f),'utf8'),{filename:f});}")
        r = subprocess.run([node, "-e", code, CORE],
                           capture_output=True, timeout=30)
        self.assertEqual(r.returncode, 0,
                         (r.stderr or r.stdout or b"").decode("utf-8", "replace"))

    def test_pointer_guard_memory_reuse_and_hardening_sources(self):
        # T1（2026-12-30 验收修复）：跨重启旧控件指针防护 / 缓冲复用 / 低风险加固 / 节流
        hook = read_core("direct_hook.js")
        agent = read_core("direct_agent.js")
        inst_src = read_root("install.py")
        for token in ("oldPid > 0", "savedQSet.pid !== pid", "RESTOREQSET skip stale pid",
                      "stale pid", "isValidBlobPtr(String(cmd.chk || ''))",
                      "fs.realpathSync(base0)", "fs.realpathSync(abs)",
                      "function shouldLogEvent(", "NOISY_EVENTS", "lastRotateCheck"):
            self.assertIn(token, agent)
        for token in ("function looksLikeQtWidget(",
                      "if (!looksLikeQtWidget(ptr(c))) return {ok: false, err: 'stale ptr'};",
                      "if (!looksLikeQtWidget(qsetCandidate))",
                      "qcheck_cand_drop",
                      # 2026-12-30 17:16：looksLikeQtWidget 的范围校验改用 fastRange()（VirtualQueryEx）
                      "var rng = fastRange(p)",
                      "Process.findModuleByAddress(vt)",
                      "function qtStrFromText(", "qstrSlots", "qtStrRelease(slot)",
                      "wfScratch.path", "wfScratch.read", "qs.obj", "args[1] = qs.obj;",
                      "healedStub = tgtJ", "stub = healedStub",
                      "now - qsetStat.lastPoll < 150",
                      "nowC - (qsetStat.lastCandPoll || 0) < 250",
                      "if (!pendingTxtHide && !qApplyReq && !qwenTake.active && !qwenBlock.active && !transDlg &&"):
            self.assertIn(token, hook)
        # 热路径快速返回先做纯 JS 判断，再取 this.threadId（省一次 native 调用）
        self.assertIn("var tidNow = this.threadId;", hook)
        # 热路径不再每轮分配不回收的路径串/UTF-16 串
        self.assertNotIn("Memory.allocUtf16String", hook)
        for token in ("def harden_state_dir(", "icacls", "*S-1-5-18:(OI)(CI)F",
                      "*S-1-5-32-544:(OI)(CI)F", "harden_state_dir(base)",
                      "MODEL_SHA256", "def sha256_file(path)", "sha256_file(target)",
                      "SHA-256 校验失败"):
            self.assertIn(token, inst_src)
        # 分段计时（P2 基准）
        eng = read_core("asr_engine.py")
        for token in ("t_extract = time.time() - t_start", "t_vad = time.time() - t_vad0",
                      "t_batch = time.time() - t_batch0", "t_segments = time.time() - t_seg0",
                      '"timings":'):
            self.assertIn(token, eng)

    def test_qset_persist_across_agent_restart_and_text_fallback(self):
        # 2026-12-30 16:2x：agent 重启后「保留标点符号」复选框指针丢失（cleanup 清 state.pid）
        #  → A：qsetLast 自带 Resolve PID 并立即落盘；B：nextCheckState 按按钮文本兜底认回。
        # 2026-12-30 17:40：direct_inject.stop()/ensure() 重启时会删除 direct.state.json，
        #   qsetLast 因此每次重启都读不回来 → 改存独立 sidecar（state/qset_last.json），
        #   启动时优先读 sidecar 并回填 state.qsetLast；失效时 forgetQSet 一并清掉 sidecar。
        agent = read_core("direct_agent.js")
        for token in ("qset_last.json", "QSET_FILE = path.join(STATE_DIR, 'qset_last.json')",
                      "function rememberQSet(", "function forgetQSet(", "state.qsetLast = null",
                      "writeFileAtomic(QSET_FILE, JSON.stringify(rec))",
                      "oldSt.qsetLast", "sideQ || oldSt.qsetLast",
                      "qsetLast: savedQSet ? { chk: savedQSet.chk",
                      "(lastQ && lastQ.pid) || oldSt.pid",
                      "forgetQSet('stale pid')",
                      "rememberQSet(payload.chk, payload.dlg)", "rememberQSet(cmd.chk, cmd.dlg)"):
            self.assertIn(token, agent)
        # 守护侧清理清单不得包含 sidecar 文件（否则又会一重启就丢）
        px = read_core("direct_inject.py")
        self.assertIn("direct.state.json", px)
        self.assertNotIn("qset_last", px)
        hook = read_core("direct_hook.js")
        for token in ("?text@QAbstractButton@@QEBA?AVQString@@XZ", "function readBtnText(",
                      "qcheckFns.text", "if (lbl === QCHECK_LABEL)",
                      "byText: true", "CLOSEPROBE_ON = false", "if (CLOSEPROBE_ON)",
                      "var CLOSEPROBE_ON = false;", "dlgDropped"):
            self.assertIn(token, hook)
        # 关闭探针默认关闭（2026-12-30 17:23 取证时临时改 true，17:44 取证完成已改回 false）
        idx = hook.index("var CLOSEPROBE_ON = false;")
        block = hook[idx:hook.index("closeprobe install", idx)]
        self.assertLess(hook.index("if (CLOSEPROBE_ON)"), hook.index("var closeSyms = ["))
        self.assertNotIn("Memory.allocUtf16String", hook)

    def test_punct_semantics_split_and_show_adopt(self):
        # 2026-12-30 16:40：编辑页/blob 恒保留标点；落轨字幕受「保留标点符号」开关控制；
        # 默认改为去标点；代理/钩子重载后由 QWidget::show 钩子按 objectName 自动认回复选框。
        hook = read_core("direct_hook.js")
        for token in ("var qcheckKeep = false;", "var qsetLast = false;",
                      "?children@QObject@@QEBAAEBV?$QList@PEAVQObject@@@@XZ",
                      "?objectName@QObject@@QEBA?AVQString@@XZ",
                      "?show@QWidget@@QEAAXXZ", "?setVisible@QWidget@@UEAAX_N@Z",
                      "function adoptFromShownWidget(", "function findOurCheckIn(",
                      "asrKeepPunctuationSettings", "send({t: 'qscan'",
                      "byName: true", "installShowAdoptHook();",
                      "Interceptor.attach(base.add(0x27f3240)",
                      "wrapDepth > 0 && !qcheckKeep", "function stripPunctText(",
                      "punctLineStat", "send({t: 'punctstrip'",
                      # 2026-12-30 17:00：条目文本来自行对象词表（line+0x28，vector<std::string>，步长 0x20），
                      # 去标点必须同时作用于词表（行文本 line+8 仅日志用）
                      "function stripStringInPlace(", "out.add(0x28).readPointer()",
                      "out.add(0x30).readPointer()", "span % 0x20",
                      "punctLineStat.words", "wordLog", "kind: 'word'",
                      # 2026-12-31 v1.0.4：探针确认词表是行对象私有副本，去标点默认打开；
                      # 0x2802280 输出向量兜底（单行短句不经过 0x27f3240）
                      "var WORDSTRIP_ON = true;", "if (!WORDSTRIP_ON) return;",
                      "Interceptor.attach(base.add(0x2802280)", "wrapOutStat",
                      "var ln = b.add(i * 0x90);",
                      # 自动认回扫描加同对象 30s 缓存
                      "var scannedOwners = {};", "(nowMs - scannedOwners[okey]) < 30000",
                      # 2026-12-30 17:15：安全落点——0x4d8dee0 返回后对条目私有文本/词表去标点
                      "Interceptor.attach(base.add(0x4d8dee0)",
                      "this._out = args[0];", "var itemStripStat",
                      "var span = end.sub(begin).toInt32();", "span % 0x90",
                      "var it = begin.add(i * 0x90);", "stripStringInPlace(it, 4096)",
                      "it.add(0x40).readPointer(), we = it.add(0x48).readPointer()",
                      "kind: 'item'",
                      # 2026-12-30 17:16：热路径改用 VirtualQueryEx 的 fastRange() 替代 Frida 的
                      # Process.findRangeByAddress（本机 Resolve 进程里单次 20–43 ms）
                      "var fastRange = (function () {", "VirtualQueryEx",
                      "if (!st) return Process.findRangeByAddress(addr);",
                      "fastRange(data)", "fastRange(begin)", "fastRange(p)", "fastRange(wb)"):
            self.assertIn(token, hook)
        # 裸 findRangeByAddress 调用只允许剩 fastRange 内部 1 处兜底
        self.assertEqual(hook.count("Process.findRangeByAddress("), 1)
        self.assertNotIn("!Process.findRangeByAddress(", hook)
        # 自动认回需在 qcheck 初始化后安装；punctsync 要把配置态写回控件
        self.assertLess(hook.index("installShowAdoptHook();"), hook.index("function installShowAdoptHook()"))
        self.assertIn("qcheckFns.setChecked(qset, k ? 1 : 0)", hook)
        self.assertIn("if (qset && !qset.isNull()) {\n      // 已从显示钩子认回", hook)
        # 守护：doc 构建一律保留标点（不再把配置 strip_punct 传给 build_doc）
        dsrc = read_root("core", "daemon.py")
        self.assertNotIn('strip_punct=bool(cfg.get("strip_punct"))', dsrc)
        self.assertEqual(dsrc.count("strip_punct=False"), 3)
        self.assertEqual(daemon.DEFAULT_CFG["strip_punct"], True)
        self.assertEqual(daemon._UI_FLAGS[0][3], True)
        self.assertIn('"strip_punct": True', read_root("install.py"))
        cfg = json.load(open(os.path.join(ROOT, "config.json"), encoding="utf-8-sig"))
        self.assertIs(cfg.get("strip_punct"), True)
        # 代理：缺键默认去标点；记录 qscan
        agent = read_core("direct_agent.js")
        for token in ("has ? !!d.strip_punct : true", "payload.t === 'qscan'",
                      "QSCAN chk=", "lastQScan"):
            self.assertIn(token, agent)

    def test_trans_text_dialog_auto_hide_after_subtitle_gen(self):
        # 2026-12-30 17:30：点击「从音频创建字幕」后转录编辑窗（UiMpAutoCaptionTextDialogImp，
        # vptr RVA 0x88ba388）不自动关闭。修复：show/setVisible(true) 按 vptr 认窗；0x4d8dee0
        # 进入时若窗可见则记标记，onLeave 只置 pendingTxtHide，由 GUI 线程 processEvents 安全点
        # 调 QWidget::hide，不在被钩函数栈内直接调 Qt。
        hook = read_core("direct_hook.js")
        for token in ("var TXTDLG_VT_RVA = 0x88ba388;", "function isTxtDlgWidget(",
                      "function captureTxtDlg(", "txtDlgRef = w;", "function qtHideFns(",
                      "?hide@QWidget@@QEAAXXZ", "?isVisible@QWidget@@QEBA_NXZ",
                      "function txtDlgVisibleNow(", "var pendingTxtHide = false;",
                      "function flushPendingTxtHide(", "if (tidNow !== guiTid) return;",
                      "f.hide(txtDlgRef);", "send({t: 'txtdlghide'",
                      "try { captureTxtDlg(args[0]); } catch (eCap1) {}",
                      "try { if (this._v) captureTxtDlg(args[0]); } catch (eCap2) {}",
                      "try { if (pendingTxtHide) flushPendingTxtHide(Process.getCurrentThreadId()); } catch (eFl) {}",
                      "if (pendingTxtHide) { try { flushPendingTxtHide(tidNow); } catch (ePh) {} }",
                      "try { this._hideTxt = txtDlgVisibleNow(); } catch (eHt) { this._hideTxt = false; }",
                      "if (this._hideTxt) pendingTxtHide = true;"):
            self.assertIn(token, hook)
        # 必须在 0x4d8dee0 的 onLeave 里、且在任何去标点提前 return 之前置 pending
        idx_le = hook.index("if (this._hideTxt) pendingTxtHide = true;")
        idx_ret = hook.index("if (!this._on) return;", idx_le)
        self.assertLess(idx_le, idx_ret)

    def test_core_stub_aligns_worker_counts_and_agent_hardening(self):
        src = read_core("direct_hook.js")
        # 跳过官方 core 时把 [rcx+0x4c] 对齐到 [rcx+0x48]（否则收尾卡 Cancelling）
        self.assertIn("if (arr.length !== 110)", src)
        self.assertIn("u8(0x48); u8(0x8b); u8(0x4c); u8(0x24); u8(0x38);", src)
        self.assertIn("u8(0x8b); u8(0x41); u8(0x48);", src)
        self.assertIn("u8(0x89); u8(0x41); u8(0x4c);", src)
        agent = read_core("direct_agent.js")
        for token in ("function withTimeout(", "withTimeout(sc.exports.restorecore()",
                      "state.lastCmdId = cmd.id", "RPC skip stale progress",
                      "Number(cmd.ts) || 0", "lastCmdId: null",
                      "function writeFileAtomic(", "require('./atomfile.js')",
                      "writeFileAtomic(STATE_FILE", "writeFileAtomic(STRIP_FLAG",
                      "writeFileAtomic(TRANSCRIBE_FLAG", "function isValidBlobPtr(",
                      "function isUnderInjDir("):
            self.assertIn(token, agent)
        atom = read_core("atomfile.js")
        for token in ("Atomics.wait(", "fs.unlinkSync(tmp)",
                      "module.exports = { writeFileAtomic"):
            self.assertIn(token, atom)
        # 守护默认刷新不切页；取消接管不再事后写入字幕
        self.assertEqual(daemon.DEFAULT_CFG["refresh_mode"], "timeline")
        dsrc = read_root("core", "daemon.py")
        for token in ("class _TakeoverCancelled(Exception)",
                      "def _takeover_cancelled()",
                      "def _cancel_after_takeover(",
                      "if takeover0 and not qh_on:",
                      "if not takeover0 and not _qh_live():",
                      "def _qh_live():",
                      "提前挂载：Resolve 一出现就拉起代理并 attach",
                      "_push_ui(1, \"正在准备…\")",
                      "except _TakeoverCancelled:",
                      "中止 Qwen 识别，不写入字幕",
                      "direct.clear_prepared(qblob)",
                      "注入前取消",
                      "空转录首次接管：ClearTranscription 取得转录句柄",
                      "direct.apply_and_inject(media, qblob, job_id)",
                      "_STATUS_LOCK = threading.RLock()",
                      "_write_json_atomic("):
            self.assertIn(token, dsrc)
        self.assertIn('"refresh_mode": "timeline"', read_root("install.py"))
        rd = read_root("README.md")
        self.assertIn("| strip_punct | true |", rd)
        self.assertIn('| refresh_mode | "timeline" |', rd)

    def test_hook_progress_bar_takeover_keeps_dialog_after_nonblocking_run(self):
        self.assert_source_tokens(
            read_core("direct_hook.js"),
            ("[0x4d9cfc0, '48895c2420555657415641574883ec70488b0529662f16']",
             "[0xff8b30, '48895c24084889742410574883ec208bfa488bf1ff152e29']",
             "ProgressSetFn = new NativeFunction(base.add(0xff8b30)",
             "qrunend", "function dropTransDlg", "st === 4 || st === 6 || st === 7",
             "qwenPct = -1; qwenPctTs = 0; qwenLabel = ''",
             "qwenprog: function(pct, label)", "qbarstat: function()",
             "if (!qwenTake.active) return '';",
             "if (!qwenTake.active) return {ok: false, ignored: true, qhold: false};",
             "if (!qwenTake.active || qwenTake.released) return;",
             "qwenPct = 0; qwenPctTs = Date.now(); qwenLabel = '';",
             "applyblob: function(blob)", "var qApplyReq = null;",
             "if (label) qwenLabel = String(label);",
             "qApplyReq = {blob: key, id: ap.id || rec.id || ''};",
             "aout = doInject(ablobp, ar.blob, arec, aap.id || arec.id || '');",
             "function initSliderFns()",
             "?GetValue@UiAbstractInvisibleSlider@BmdDavUI@@QEBANXZ",
             "?SetValue@UiAbstractInvisibleSlider@BmdDavUI@@QEAAXN@Z",
             "var QSLIDER_BASE_OFF = 0x30;",
             "var slBase = qslider.add(QSLIDER_BASE_OFF);",
             # 2026-12-30 15:20（方案 B）：默认上限 9 写成 qSliderTarget（记住用户手动改过的值）
             "var tgt = qSliderTarget;",
             "if (!(Math.abs(before - tgt) <= 1e-6)) sf.set(slBase, tgt);",
             "var after = sf.get(slBase);",
             "var qslider = null;"),
            absent=("send({t: 'qdone'",))
        self.assert_source_tokens(
            read_core("direct_agent.js"),
            ("cmd.action === 'progress'", "cmd.action === 'qbarstat'",
             "payload.t === 'qrunend'", "payload.t === 'qidle'",
             "cmd.action === 'applyblob'", "script.exports.applyblob(cmd.blob)",
             "payload.t === 'qlen'"))
        self.assert_source_tokens(
            read_core("direct_inject.py"),
            ("def apply_and_inject(media, blob, job_id, timeout=20.0)",
             '"action": "applyblob"'))

    def test_hook_qblock_cancels_before_releasing_worker(self):
        # B1（2026-12-30）：已登记素材再点「转录」走 qblock 时，worker 必须先在入口桩挂起，
        # 由 GUI 线程先 CancelTransFn 再写 flags[8]=1 放行，复刻 qwen-done 已验证成功的关闭时序；
        # 旧写法 released=1 直接放行 worker，会卡在 Cancelling(5)。
        src = read_core("direct_hook.js")
        a = src.index("function startQwenBlock(dlg)")
        b = src.index("function releaseTakeover(", a)
        block = src[a:b]
        self.assertIn("qHoldMem.add(0).writeS32(1)", block)
        self.assertIn("qHoldMem.add(4).writeS32(0)", block)
        self.assertIn("qHoldMem.add(8).writeS32(0)", block)
        self.assertNotIn("qHoldMem.add(8).writeS32(1)", block)
        c = src.index("if (qwenBlock.active && !qwenBlock.fired", b)
        d = src.index("var st = transStatus();", c)
        handler = src[c:d]
        self.assertIn("CancelTransFn(transDlg)", handler)
        self.assertIn("qHoldMem.add(8).writeS32(1)", handler)
        self.assertIn("released: true", handler)
        self.assertLess(handler.index("CancelTransFn(transDlg)"),
                        handler.index("qHoldMem.add(8).writeS32(1)"))

    def test_hook_dlg_probe_installed_for_bug1(self):
        # 2026-12-30 Bug1/A1：只读探针挂在 0x4d8b980 / 0x4d8a040 入口，记录 ret/参数/回溯，不写内存
        src = read_core("direct_hook.js")
        a = src.index("var dlgProbeStat")
        b = src.index("官方转录接管入口补丁", a)
        block = src[a:b]
        self.assertIn("Interceptor.attach(base.add(0x4d8b980)", block)
        self.assertIn("Interceptor.attach(base.add(0x4d8a040)", block)
        # 第二轮探针：0x4d8a3a0 / 0x4d8c5f0 / 0x4d8ed50 / 0x4d911b0
        for addr in ("0x4d8a3a0", "0x4d8c5f0", "0x4d8ed50", "0x4d911b0"):
            self.assertIn("Interceptor.attach(base.add(%s)" % addr, block)
        self.assertIn("t:'dlgprobe'", block)
        self.assertIn("Thread.backtrace", block)
        self.assertNotIn(".write", block)

    def test_hook_closeprobe_for_edit_window(self):
        # 2026-12-30 问题1（A）：只读探针挂 Qt 导出函数 QWidget::close / closeEvent / hideEvent，
        # 上报 this/vptr/返回地址/回溯，定位官方「从音频创建字幕」自动关编辑窗的入口；不写内存。
        src = read_core("direct_hook.js")
        a = src.index("var closeProbeStat")
        b = src.index("官方转录接管入口补丁", a)
        block = src[a:b]
        for sym in ("?close@QWidget@@QEAA_NXZ",
                    "?closeEvent@QWidget@@MEAAXPEAVQCloseEvent@@@Z",
                    "?closeEvent@QDialog@@MEAAXPEAVQCloseEvent@@@Z",
                    "?hide@QWidget@@QEAAXXZ",
                    "?setVisible@QWidget@@UEAAX_N@Z",
                    "?show@QWidget@@QEAAXXZ",
                    "?done@QDialog@@UEAAXH@Z",
                    "?accept@QDialog@@UEAAXXZ"):
            self.assertIn(sym, block)
        self.assertIn("Module.findGlobalExportByName", block)
        self.assertIn("t:'closeprobe'", block)
        self.assertIn("t:'closeprobe_ready'", block)
        self.assertIn("Thread.backtrace", block)
        # 2026-12-30 17:26：配额 400→2000；setVisible/show/hide 只在顶层窗口（isWindow）上报，
        # 避免控件树刷新噪声耗尽配额（17:23 复现无记录的原因）
        self.assertIn("?isWindow@QWidget@@QEBA_NXZ", block)
        self.assertIn("isWinFn", block)
        self.assertIn("closeProbeStat.dropped", block)
        self.assertIn("max: 2000", block)
        self.assertNotIn(".write", block)
        agent = read_core("direct_agent.js")
        for token in ("payload.t === 'closeprobe'", "payload.t === 'closeprobe_ready'",
                      "state.closeLog", "CLOSEPROBE_READY"):
            self.assertIn(token, agent)
        # 性能：状态落盘合并（120ms 防抖）+ 退出立即落盘 + 已连接后 2 秒才枚举一次进程
        for token in ("function saveStateNow()", "}, 120);", "lastProcCheck < 2000",
                      "lastGetLogKey"):
            self.assertIn(token, agent)
        # 2026-12-30 16:00 官方转录误放行：hook_ready 时必须清掉上一会话的 getseg 序号/日志
        a = agent.index("payload.t === 'hook_ready'")
        b = agent.index("payload.t === 'err'", a)
        block = agent[a:b]
        for token in ("state.seq = 0;", "state.getLog = [];", "state.lastGet = null;",
                      "HOOK_READY seq reset"):
            self.assertIn(token, block)
        dinj = read_core("direct_inject.py")
        self.assertIn("cur_seq and cur_seq < after_seq", dinj)
        self.assertIn("eff_after = 0", dinj)

    def test_hook_qblock_requires_nonempty_transcript(self):
        # 2026-12-30 问题2：用户「清除转录」后 blob 句柄仍在但 size=0；
        # qblock 命中条件必须要求当前段数 > 0 且与 Qwen 词数一致，否则回落 qhold 重新注入。
        src = read_core("direct_hook.js")
        a = src.index("function qwenTargetKeyFromRun(args)")
        b = src.index("function startQwenBlock(", a)
        block = src[a:b]
        self.assertIn("lg.size > 0", block)
        self.assertIn("lg.size === rget.words.length", block)

    def test_sticky_qwen_marks_survive_clearprep_and_agent_restart(self):
        # 2026-12-31 v1.0.4（再次点击「转录」A 方案）：持久词表标记 + 强制 qblock + 强制回填。
        # sticky 不随 clearprep 删除，并由 agent sidecar 跨重载恢复；目标识别/文本提交/清旧拦截
        # 全部改走 lookupRec（prepared 缺失时用 sticky 顶上）。
        hook = read_core("direct_hook.js")
        for token in ("var sticky = {};", "function stickyPut(key, rec)",
                      "function stickyDel(key)", "function lookupRec(key)",
                      "function allRecKeys()", "stickyPut(key, rec);",
                      "stickyPut(key, rec2);", "restoresticky: function(entries)",
                      "sticky_restored", "if (clearUiDepth > 0) stickyDel(key);",
                      "var rec = lookupRec(key);",
                      "var tlRec = srcBlob ? lookupRec(srcBlob) : null;",
                      "var rget = lookupRec(lg.blob);", "ks = allRecKeys();",
                      "(curKeep.count === 0 || curKeep.count === rec.words.length)"):
            self.assertIn(token, hook)
        # 0x4d9ecc0 只读探针（txtfn_4d9ecc0）与 txtdlg_show 临时事件用完已移除
        self.assertNotIn("txtfn_4d9ecc0", hook)
        self.assertNotIn("txtdlg_show", hook)
        agent = read_core("direct_agent.js")
        for token in ("const STICKY_FILE", "function loadStickyStore()",
                      "function saveStickyStore()", "payload.t === 'sticky_set'",
                      "payload.t === 'sticky_del'", "restoresticky(stk.entries)",
                      "STICKY_RESTORED", "RESTORESTICKY",
                      "Number(stk.pid) === Number(pid)"):
            self.assertIn(token, agent)
        # clearprep 只清 prepared，不得动 sticky
        a = hook.index("clearprep: function(blob){")
        b = hook.index("getprep: function(){", a)
        self.assertNotIn("sticky", hook[a:b])
        # 重载后恢复必须在 attached 之前、钩子加载完成之后调用
        self.assertLess(agent.index("await sc.load();"), agent.index("restoresticky(stk.entries)"))
        self.assertLess(agent.index("restoresticky(stk.entries)"), agent.index("state.attached = true"))

    def test_hook_natural_wrap_breaks_at_punctuation(self):
        # 2026-12-30 问题3（方案B）：WrapSegments 长度表改写为「句末/分句标点优先」的自然行界
        src = read_core("direct_hook.js")
        for token in ("function wrapEndKind(", "function wrapNaturalPlan(",
                      "function wrapNaturalEncode(", "function wrapNaturalVerify(",
                      "function wrapNatural(", "wrapNatural(chars, txts, lim)",
                      "t: 'wrapnat'"):
            self.assertIn(token, src)
        # 2026-12-30 15:20（方案 B）：标点等级从 WVS2 词表带入自然断句（字幕可无标点）
        for token in ("var isV2 = (magic === 'WVS2');", "function punctIdxOf(",
                      "function wrapPunctKinds(", "Math.max(wrapEndKind(txts[i]), pk ? pk[i] : 0)",
                      "punctWords: npk"):
            self.assertIn(token, src)
        # 默认每行字符上限 9，且记住用户手动改过的值（不再写死 9）
        for token in ("var qSliderTarget = 9;", "var tgt = qSliderTarget;",
                      "if (!(Math.abs(before - tgt) <= 1e-6)) sf.set(slBase, tgt);",
                      "qSliderWritten = after;", "t: 'qlen_user'"):
            self.assertIn(token, src)
        self.assertNotIn("sf.set(slBase, 9)", src)


class DaemonLogicTest(TempDirCase):
    def test_inject_ops_carries_punct_levels(self):
        # 2026-12-30（自然断句方案 B）：_inject_ops_from_doc 把词的标点等级 p 带进 ops
        doc = {"language": "zh-CN", "segments": [{
            "start": "00:00:00:00", "end": "00:00:02:00",
            "text": "我有一个太阳还有一个月亮",
            "words": [
                {"start": "00:00:00:00", "end": "00:00:00:12", "text": "我", "p": 0},
                {"start": "00:00:00:12", "end": "00:00:01:00", "text": "太阳", "p": 1},
                {"start": "00:00:01:00", "end": "00:00:02:00", "text": "月亮", "p": 2},
            ]}]}
        ops = daemon._inject_ops_from_doc(doc, 30.0)
        self.assertEqual([o.get("p") for o in ops], [0, 1, 2])
        self.assertEqual([o["t"] for o in ops], ["我", "太阳", "月亮"])

    def test_official_submit_reregisters_words_before_settranscription(self):
        # 2026-12-30 15:05（Bug1 / A1 修正）：_official_and_segment_inject 先清 prepared，
        # 必须在 SetTranscription 之前重新 register_blob(blob, ops)，让官方提交里
        # SetSegments(ret 1f736fd) 命中 native_commit replaced:true 分支，同一次 Do 内部
        # 的对话框填充链才会读到 Qwen 词表而非占位 "(...)"。
        calls = []

        class FakeDirect:
            def clear_prepared(self, blob):
                calls.append("clear")

            def register_blob(self, blob, words, reg_id=None):
                calls.append("register")
                return "reg-test"

            def state_seq(self):
                return 1

            def wait_get(self, *a, **k):
                calls.append("wait")
                return "0xabc"

            def prepare_blob(self, blob, words):
                calls.append("prepare")
                return "job-1"

            def trigger_and_inject(self, media, job_id):
                calls.append("trigger")
                return True, {}, {"segments": []}

        class FakeMedia:
            def SetTranscription(self, doc):
                calls.append("SetTranscription")
                return True

            def GetTranscription(self):
                return {"segments": [{"words": [{"text": "x"}]}]}

        self.patch(daemon, "direct", FakeDirect())
        ok, payload, cur, blob_used = daemon._official_and_segment_inject(
            FakeMedia(), {"segments": []}, [{"t": "x", "s": 0.0, "e": 0.1}],
            "0xabc", 25.0, False)
        self.assertTrue(ok)
        self.assertEqual(blob_used, "0xabc")
        self.assertEqual(calls[:3], ["clear", "register", "SetTranscription"])
        self.assertIn("trigger", calls)

    def test_ensure_prepared_skips_gettranscription_when_registered(self):
        # 性能 P0：同一代理实例里词表已登记 → 直接返回，不再调 mi.GetTranscription()（跨桥全量序列化）
        import hashlib
        mpath = os.path.join(self.tmp, "a.mp4")
        with open(mpath, "wb") as f:
            f.write(b"0")
        key, sig, blob = "k1", "s1", "0xabc"
        reg_id = "reg-" + hashlib.sha1(("%s|%s|%s" % (blob, sig, key)).encode()).hexdigest()[:12]
        calls = {"get": 0, "register": 0}

        class FakeDirect:
            def running_pid(self):
                return 4321

            def state(self):
                return {"prepared": {blob: {"id": reg_id, "mode": "register"}}}

            def register_blob(self, *a, **k):
                calls["register"] += 1
                return reg_id

        class FakeMedia:
            def GetTranscription(self):
                calls["get"] += 1
                return {"segments": [{"words": [{"text": "x"}]}]}

        self.patch(daemon, "direct", FakeDirect())
        self.patch(daemon, "_cache_key", lambda *a, **k: (key, ""))
        self.patch(daemon, "_asr_sig", lambda cfg: sig)
        self.patch(daemon, "_cache_get", lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应查缓存")))
        old = dict(daemon._PREP_CACHE)
        try:
            daemon._PREP_CACHE.clear()
            daemon._PREP_CACHE[mpath] = {"key": key, "sig": sig, "agent": 4321,
                                         "blob": blob, "reg_id": reg_id}
            daemon._ensure_prepared(FakeMedia(), mpath, 30.0, {}, False)
            self.assertEqual(calls["get"], 0)
            self.assertEqual(calls["register"], 0)
            # 换了代理进程（agent pid 变化）→ 缓存失效，走一次完整路径
            class FakeDirect2(FakeDirect):
                def running_pid(self):
                    return 9999
            self.patch(daemon, "direct", FakeDirect2())
            self.patch(daemon, "_cache_get", lambda *a, **k: None)
            daemon._ensure_prepared(FakeMedia(), mpath, 30.0, {}, False)
            self.assertNotIn(mpath, daemon._PREP_CACHE)
        finally:
            daemon._PREP_CACHE.clear()
            daemon._PREP_CACHE.update(old)

    def test_needs_work_fresh_window_and_caps_cache(self):
        # 性能 P0：fresh_secs 默认值必须明显大于 10 秒轮询周期；能力检查通过后对同一 rs 对象缓存
        import inspect
        d = inspect.signature(daemon._needs_work).parameters["fresh_secs"].default
        self.assertGreaterEqual(d, 30.0)

        class RS:
            n = 0

            def IsStudio(self):
                RS.n += 1
                return True

            def GetVersionString(self):
                return "21.2.2"
        rs = RS()
        old = list(daemon._CAP_CACHE)
        try:
            daemon._CAP_CACHE[0] = daemon._CAP_CACHE[1] = None
            self.assertTrue(daemon._check_resolve_caps(rs)[0])
            self.assertTrue(daemon._check_resolve_caps(rs)[0])
            self.assertEqual(RS.n, 1)
        finally:
            daemon._CAP_CACHE[0], daemon._CAP_CACHE[1] = old[0], old[1]

    def setUp(self):
        self.tmp = self.make_tmp("asrdirect_daemon_")
        self.patch(statefile, "STATE_DIR", os.path.join(self.tmp, "state"))
        os.makedirs(statefile.STATE_DIR, exist_ok=True)
        self.logs = []
        self.patch(daemon, "log", lambda m: self.logs.append(str(m)))
        self.patch_list(daemon._JOB_SEQ, [0])
        self.patch_list(daemon._LAST_FAIL, [""])
        daemon._FAIL.clear()
        self.addCleanup(daemon._FAIL.clear)
        for name in ("_WAIT", "_WAIT_LOG"):
            d = getattr(daemon, name)
            old = dict(d)
            d.clear()

            def restore(d=d, old=old):
                d.clear()
                d.update(old)

            self.addCleanup(restore)
        daemon._DOC_CACHE.clear()
        self.addCleanup(daemon._DOC_CACHE.clear)
        self.media = os.path.join(self.tmp, "a.mp3")
        with open(self.media, "wb") as f:
            f.write(b"123456")

    def test_write_status_concurrent_keeps_valid_file(self):
        tmp = self.make_tmp("asrdirect_status_conc_")
        self.patch(daemon, "STATE_DIR", tmp)
        self.patch(daemon, "STATUS_LUA", os.path.join(tmp, "status.lua"))
        self.patch(daemon, "HB_FILE", os.path.join(tmp, "hb.txt"))
        errors = []
        barrier = threading.Barrier(6)

        def worker(idx):
            try:
                barrier.wait(timeout=5)
                for j in range(40):
                    daemon.write_status(state="s-%d-%d" % (idx, j), pct=j, running=1)
            except Exception as e:
                errors.append(repr(e))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)
        self.assertEqual(errors, [])
        with open(daemon.STATUS_LUA, "r", encoding="utf-8") as f:
            lines = [ln for ln in f.read().splitlines() if ln]
        d = dict(ln.split("=", 1) for ln in lines if "=" in ln)
        self.assertEqual(d.get("running"), "1")
        self.assertIn("state", d)
        self.assertEqual([n for n in os.listdir(tmp) if n.endswith(".tmp")], [])

    def test_apply_ui_toggle_atomic_write_and_failure_keeps_old_config(self):
        tmp = self.make_tmp("asrdirect_cfg_")
        self.patch(daemon, "ROOT", tmp)
        flag = os.path.join(tmp, "strip.set")
        self.patch(daemon, "_UI_FLAGS", ((flag, "strip_punct", "去除标点", False),))
        self.patch(daemon, "_UI_VALUES", ())
        cfg_path = os.path.join(tmp, "config.json")
        old = {"strip_punct": False, "keep": "x"}
        self._write_json(cfg_path, old)
        with open(flag, "w", encoding="utf-8") as f:
            f.write("1")
        out = daemon._apply_ui_toggle(dict(old))
        self.assertTrue(out["strip_punct"])
        with open(cfg_path, "r", encoding="utf-8") as f:
            saved = json.load(f)
        self.assertTrue(saved["strip_punct"])
        self.assertEqual(saved["keep"], "x")
        self.assertEqual([n for n in os.listdir(tmp) if n.endswith(".tmp")], [])
        # 写回失败：旧 config 仍完整可解析，临时文件不残留
        with open(flag, "w", encoding="utf-8") as f:
            f.write("0")

        def boom(src, dst):
            raise OSError("busy")

        self.patch(daemon.os, "replace", boom)
        daemon._apply_ui_toggle({"strip_punct": True, "keep": "x"})
        with open(cfg_path, "r", encoding="utf-8") as f:
            still = json.load(f)
        self.assertTrue(still["strip_punct"])
        self.assertEqual(still["keep"], "x")
        self.assertEqual([n for n in os.listdir(tmp) if n.endswith(".tmp")], [])

    def test_proj_drop_frame_none_and_property_errors_safe(self):
        self.assertFalse(daemon._proj_drop_frame(None, None))
        self.assertFalse(daemon._proj_drop_frame(None, object()))

        class Boom:
            def GetSetting(self, *a, **k):
                raise RuntimeError("boom")

            def GetCurrentTimeline(self):
                raise RuntimeError("boom")

        self.assertFalse(daemon._proj_drop_frame(Boom(), Boom()))

    def test_worker_sync_backend_updates_cfg_without_rebuild(self):
        class FakeBackend:
            name = "fake"
            last_stats = {}

            def __init__(self):
                self.chars_seen = None

            def available(self):
                return True

            def unload(self, log=None):
                return 0

            def transcribe(self, path, chars=12, log=None, progress=None,
                           stage=None, need_words=False, batch_progress=None):
                self.chars_seen = chars
                return []

        made = []

        def fake_get(*a, **k):
            b = FakeBackend()
            made.append(b)
            return b

        self.patch(daemon.backends, "get", fake_get)
        cfg = dict(daemon.DEFAULT_CFG)
        w = daemon.Worker(cfg)
        self.assertEqual(len(made), 1)
        cfg2 = dict(cfg)
        cfg2["chars"] = 16
        self.assertFalse(w.sync_backend(cfg2))
        self.assertEqual(w.cfg["chars"], 16)
        w.transcribe("x")
        self.assertEqual(made[0].chars_seen, 16)
        cfg3 = dict(cfg2)
        cfg3["asr_model"] = "1.7b"
        self.assertTrue(w.sync_backend(cfg3))
        self.assertEqual(len(made), 2)
        self.assertEqual(w.cfg["asr_model"], "1.7b")

    def test_needs_work_head_protection_and_job_seq(self):
        tr1 = {"segments": [{"start": "00:00:00:00", "end": "00:00:01:00",
                             "speaker": "1",
                             "words": [{"text": "你好世界啊今天天气不错"}]}]}
        fp1, segs1 = daemon._fp(tr1)
        statefile.save(self.media, fp1, segs1, "sig1", job_seq=5,
                       struct_value=statefile.struct(tr1), tr=tr1)
        # 人工改字并拆段：开头一致、job_seq 未变 → 保留
        tr_edit = {"segments": [
            {"start": "00:00:00:00", "end": "00:00:00:15", "speaker": "1",
             "words": [{"text": "你好世界啊"}]},
            {"start": "00:00:00:15", "end": "00:00:01:00", "speaker": "1",
             "words": [{"text": "今天天气不错"}]},
        ]}
        media = types.SimpleNamespace(GetTranscription=lambda: tr_edit)
        need, why = daemon._needs_work(media, self.media, "sig1", job_seq=5,
                                       fresh_secs=0)
        self.assertFalse(need, why)
        # 官方重新转录（job_seq 变了）即使开头相同也要重做
        tr_official = {"segments": [{"start": "00:00:00:00",
                                     "end": "00:00:01:00", "speaker": "1",
                                     "words": [{"text": "你好世界啊今天完全不同"}]}]}
        statefile.save(self.media, fp1, segs1, "sig1", job_seq=5,
                       struct_value=statefile.struct(tr1), tr=tr1)
        media2 = types.SimpleNamespace(GetTranscription=lambda: tr_official)
        need2, why2 = daemon._needs_work(media2, self.media, "sig1",
                                         job_seq=6, fresh_secs=0)
        self.assertTrue(need2, why2)
        # 老状态没有 head：旧 struct 分支兜底
        st = statefile.load(self.media)
        st.pop("head", None)
        with open(statefile.state_path(self.media), "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False)
        tr_changed = {"segments": [{"start": "00:00:00:00",
                                    "end": "00:00:01:00", "speaker": "1",
                                    "words": [{"text": "文字被人改过了"}]}]}
        media3 = types.SimpleNamespace(GetTranscription=lambda: tr_changed)
        need3, why3 = daemon._needs_work(media3, self.media, "sig1",
                                         job_seq=5, fresh_secs=0)
        self.assertFalse(need3, why3)

    def test_fail_gate_long_cooldown_and_file_change_reset(self):
        daemon._FAIL.clear()
        cfg = dict(daemon.DEFAULT_CFG)
        for _ in range(3):
            daemon._fail_note(self.media, cfg, "boom")
            daemon._FAIL[self.media]["t"] = time.time() - 99999
        daemon._FAIL[self.media]["t"] = time.time()
        skip, why = daemon._fail_gate(self.media, cfg)
        self.assertTrue(skip)
        self.assertIn("秒后重试", why)
        daemon._FAIL[self.media]["t"] = time.time() - daemon._FAIL_LONG_WAIT - 1
        skip, why = daemon._fail_gate(self.media, cfg)
        self.assertFalse(skip, why)
        # 文件变化 → 重置
        daemon._FAIL[self.media]["t"] = time.time()
        now = time.time() + 10
        os.utime(self.media, (now, now))
        with open(self.media, "ab") as f:
            f.write(b"x")
        skip, why = daemon._fail_gate(self.media, cfg)
        self.assertFalse(skip, why)

    def test_caps_requires_2122(self):
        class RS:
            def __init__(self, ver, studio=True):
                self.ver = ver
                self.studio = studio

            def IsStudio(self):
                return self.studio

            def GetVersionString(self):
                return self.ver

        ok, why = daemon._check_resolve_caps(RS("21.2.2"))
        self.assertTrue(ok, why)
        ok, why = daemon._check_resolve_caps(RS("21.2.1"))
        self.assertFalse(ok)
        self.assertIn("不匹配", why)
        ok, why = daemon._check_resolve_caps(RS("21.2.2", studio=False))
        self.assertFalse(ok)
        self.assertIn("Studio", why)

        class RSNoVer:
            def IsStudio(self):
                return True

        ok, why = daemon._check_resolve_caps(RSNoVer())
        self.assertFalse(ok)

    def test_pub_auto_exit_and_rotate_log(self):
        old = (daemon.STATE_DIR, daemon.STATUS_LUA, daemon.HB_FILE,
               daemon.LOG_FILE)
        try:
            daemon.STATE_DIR = os.path.join(self.tmp, "pub_state")
            os.makedirs(daemon.STATE_DIR, exist_ok=True)
            daemon.STATUS_LUA = os.path.join(daemon.STATE_DIR, "status.lua")
            daemon.HB_FILE = os.path.join(daemon.STATE_DIR, "hb.txt")
            daemon.LOG_FILE = os.path.join(self.tmp, "daemon.log")
            with open(daemon.LOG_FILE, "w", encoding="utf-8") as f:
                f.write("old-line\n")
            daemon._rotate_log("测试工程")
            with open(daemon.LOG_FILE + ".1", encoding="utf-8") as f:
                self.assertIn("old-line", f.read())
            with open(daemon.LOG_FILE, encoding="utf-8") as f:
                self.assertIn("测试工程", f.read())
            cfg = dict(daemon.DEFAULT_CFG)
            cfg["auto_exit_with_resolve"] = True
            daemon._pub(cfg, state="x")
            with open(daemon.STATUS_LUA, encoding="utf-8") as f:
                self.assertIn("auto_exit=1", f.read())
            cfg["auto_exit_with_resolve"] = False
            daemon._pub(cfg, state="x")
            with open(daemon.STATUS_LUA, encoding="utf-8") as f:
                self.assertIn("auto_exit=0", f.read())
        finally:
            daemon.STATE_DIR, daemon.STATUS_LUA, daemon.HB_FILE, daemon.LOG_FILE = old


class UserdictTest(TempDirCase):
    def test_reload_userdict_does_not_leak_file_handle(self):
        tmp = self.make_tmp("asrdirect_udict_")
        p = os.path.join(tmp, "userdict.txt")
        with open(p, "w", encoding="utf-8") as f:
            f.write("测试专用词\n")
        old = dict(TR._JIEBA)
        self.addCleanup(lambda: (TR._JIEBA.clear(), TR._JIEBA.update(old)))
        self.patch(TR, "_udict_path", lambda: p)
        TR._cut_cjk("测试")          # 确保 jieba 已初始化
        self.assertIsNotNone(TR._JIEBA["mod"])
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            TR._JIEBA["udict"] = None
            TR._reload_userdict(TR._JIEBA["mod"])
            gc.collect()
        leaks = [str(w.message) for w in caught
                 if issubclass(w.category, ResourceWarning)]
        self.assertEqual(leaks, [])


class EngineTest(unittest.TestCase):
    def test_looks_anomalous_single_char_allowed(self):
        self.assertFalse(asr_engine._looks_anomalous("好"))
        self.assertFalse(asr_engine._looks_anomalous("嗯"))
        self.assertTrue(asr_engine._looks_anomalous(""))
        self.assertTrue(asr_engine._looks_anomalous("   "))
        self.assertTrue(asr_engine._looks_anomalous("啊啊啊啊啊"))
        self.assertTrue(asr_engine._looks_anomalous("asr_text 泄漏"))


class InstallTest(TempDirCase):
    def test_deploy_copies_core_and_root_files(self):
        tmp = self.make_tmp("asrdirect_deploy_")
        self.patch(inst, "PAYLOAD", os.path.join(tmp, "no_payload"))
        base = os.path.join(tmp, "base")
        n = inst.deploy(base)
        self.assertGreater(n, 0)
        for rel in ["core/daemon.py", "core/direct_hook.js",
                    "core/direct_agent.js", "core/atomfile.js",
                    "core/statefile.py", "core/transcription.py",
                    "AsrDirect.lua", "AsrDirectWatcher.vbs",
                    "run.cmd", "config.json"]:
            self.assertTrue(os.path.isfile(os.path.join(base, rel)), rel)

    def test_ensure_ascii_link_creates_junction_without_cmd(self):
        if os.name != "nt":
            self.skipTest("仅 Windows")
        tmp = self.make_tmp("asrdirect_link_")
        base = os.path.join(tmp, "中文目录")
        os.makedirs(base)
        link = os.path.join(tmp, "AsciiLink")
        self.patch(inst, "ASCII_LINK", link)

        def cleanup_link():
            try:
                if os.path.lexists(link):
                    os.rmdir(link)
            except OSError:
                pass

        self.addCleanup(cleanup_link)
        out = inst.ensure_ascii_link(base)
        self.assertEqual(out, link)
        self.assertTrue(inst.is_junction(link))
        with open(os.path.join(base, "probe.txt"), "w", encoding="utf-8") as f:
            f.write("ok")
        self.assertTrue(os.path.isfile(os.path.join(link, "probe.txt")))
        self.assertNotIn('"mklink"', read_root("install.py"))

    def test_ensure_node_dynamic_source(self):
        tmp = self.make_tmp("asrdirect_node_")
        src = os.path.join(tmp, "srcnode")
        os.makedirs(os.path.join(src, "node_modules", "frida"))
        os.makedirs(os.path.join(src, "node_modules", "bindings"))
        with open(os.path.join(src, "node.exe"), "wb") as f:
            f.write(b"MZ")
        for rel in (("node_modules", "frida", "package.json"),
                    ("node_modules", "bindings", "package.json")):
            with open(os.path.join(src, *rel), "w", encoding="utf-8") as f:
                f.write("{}")
        self.patch_env("ASRDIRECT_NODE_SRC", src)
        self.patch(inst, "PAYLOAD", os.path.join(tmp, "no_payload"))
        base = os.path.join(tmp, "base")
        self.assertTrue(inst.ensure_node(base))
        self.assertTrue(os.path.isfile(os.path.join(base, "node", "node.exe")))
        self.assertTrue(os.path.isfile(os.path.join(base, "node", "node_modules",
                                                    "frida", "package.json")))
        self.assertTrue(os.path.isdir(os.path.join(base, "node", "node_modules",
                                                   "bindings")))

    def test_fetch_repo_repairs_truncated_and_oversized_weight(self):
        tmp = self.make_tmp("asrdirect_fetch_")
        self.patch(inst, "MIRRORS", [("fake", "http://example/%s/")])
        self.patch(inst, "SMALL_FILES", [])
        self.patch(inst, "remote_size", lambda url: 200)
        calls = []

        def fake_download(url, dst, timeout=30, tries=8):
            calls.append(os.path.getsize(dst) if os.path.exists(dst) else 0)
            with open(dst, "wb") as f:
                f.write(b"z" * 200)
            return True

        self.patch(inst, "download", fake_download)
        dst = os.path.join(tmp, "model")
        os.makedirs(dst)
        w = os.path.join(dst, inst.WEIGHT)
        with open(w, "wb") as f:
            f.write(b"z" * 100)
        miss = inst.fetch_repo("repo/test", dst)
        self.assertEqual(miss, [])
        self.assertEqual(os.path.getsize(w), 200)
        self.assertEqual(calls[0], 100)
        # 超大损坏文件：先删再重下
        with open(w, "wb") as f:
            f.write(b"z" * 300)
        calls.clear()
        miss = inst.fetch_repo("repo/test", dst)
        self.assertEqual(miss, [])
        self.assertEqual(os.path.getsize(w), 200)
        self.assertEqual(calls[0], 0)

    def test_fetch_repo_pinned_sha256_mismatch_is_rejected(self):
        tmp = self.make_tmp("asrdirect_sha_")
        self.patch(inst, "MIRRORS", [("fake", "http://example/%s/")])
        self.patch(inst, "SMALL_FILES", [])
        self.patch(inst, "remote_size", lambda url: 200)
        pin = {"src": {"model.safetensors": "0" * 64}}
        self.patch(inst, "MODEL_SHA256", pin)

        def fake_download(url, dst, timeout=30, tries=8):
            with open(dst, "wb") as f:
                f.write(b"z" * 200)
            return True

        self.patch(inst, "download", fake_download)
        dst = os.path.join(tmp, "model")
        miss = inst.fetch_repo("src", dst)
        self.assertIn(inst.WEIGHT, miss)
        self.assertFalse(os.path.exists(os.path.join(dst, inst.WEIGHT)))
        # 与本地模型表格式自检：所有哈希均为 64 位十六进制
        for repo, files in inst.MODEL_SHA256.items():
            for fn, h in files.items():
                self.assertEqual(len(h), 64, (repo, fn))
                int(h, 16)

    def test_harden_state_dir_applies_acl(self):
        if os.name != "nt":
            self.skipTest("仅 Windows")
        tmp = self.make_tmp("asrdirect_acl_")
        os.makedirs(os.path.join(tmp, "state"))
        ok = inst.harden_state_dir(tmp)
        if not ok:
            self.skipTest("icacls 不可用或被环境拒绝")
        r = subprocess.run(["icacls", os.path.join(tmp, "state")],
                           capture_output=True, timeout=30)
        out = (r.stdout or b"").decode("mbcs", "replace")
        user = os.environ.get("USERNAME") or ""
        if user:
            self.assertIn(user, out)

    def test_uninstall_removes_node_docs_and_control_files(self):
        tmp = self.make_tmp("asrdirect_uninst_")
        base = os.path.join(tmp, "base")
        for d in ["core", "state", "logs", "node", "docs", "output"]:
            os.makedirs(os.path.join(base, d), exist_ok=True)
        for rel in ["core/daemon.py", "node/node.exe", "docs/a.txt",
                    "AsrDirect.lua", "AsrDirectWatcher.vbs",
                    "纠正词典.txt", "config.json"]:
            p = os.path.join(base, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w", encoding="utf-8") as f:
                f.write("x")
        util = os.path.join(tmp, "resolve_util")
        os.makedirs(util, exist_ok=True)
        self.patch(inst, "RESOLVE_UTIL", util)
        self.patch(inst, "LEGACY_MENU_DIRS", ())
        self.patch(inst, "LEGACY_MENU_FILES", ())
        self.patch(inst.time, "sleep", lambda s: None)
        appdata = os.path.join(tmp, "appdata")
        self.patch_env("APPDATA", appdata)
        os.makedirs(os.path.join(appdata, "Microsoft", "Windows",
                                 "Start Menu", "Programs", "Startup"),
                    exist_ok=True)
        a = types.SimpleNamespace(base=base, models_dir="",
                                  remove_models=False, yes=True)
        rc = inst.do_uninstall(a)
        self.assertEqual(rc, 0)
        for rel in ["core", "node", "docs", "AsrDirect.lua",
                    "AsrDirectWatcher.vbs", "纠正词典.txt", "config.json"]:
            self.assertFalse(os.path.exists(os.path.join(base, rel)), rel)


class Hardening20261231Test(unittest.TestCase):
    """2026-12-31 审查修复回归：字幕联动健壮性 / daemon 校验兜底 / aiassist 探针优化。"""

    def test_subsync_hardening_sources(self):
        ss = read_core("subsync.py")
        for token in ("raw_items = tl.GetItemListInTrack(ctype, cidx)",
                      "if raw_items is None:",
                      "if any(r is None for r in ranges):",
                      "if not cur2 and prev:",
                      "treat as transient, skip (no subtitle deleted)",
                      "old_ranges = self._clip_ranges",
                      "self._clip_ranges = old_ranges",
                      "1 <= sub_t <= 99 and 1 <= clip_t <= 99",
                      "end = chunk.rfind(b'\\n')",
                      "self._ev_off += end + 1",
                      "self.ss.stop_ev = self._stop_ev",
                      "if not ranges:\n            return"):
            self.assertIn(token, ss)
        self.assertNotIn("        ranges = merge_ranges(ranges)\n        tl = self._tl()", ss)

    def test_daemon_validator_fallback_without_subsync(self):
        old = daemon.SS
        try:
            daemon.SS = None
            v = daemon._valid_subsync_track
            self.assertTrue(v(""))
            self.assertTrue(v("off"))
            self.assertTrue(v("ST1=A1"))
            self.assertTrue(v("st2 = v3"))
            self.assertFalse(v("ST0=A1"))
            self.assertFalse(v("ST1=A100"))
            self.assertFalse(v("ST1=A1;rm"))
            self.assertFalse(v("junk"))
        finally:
            daemon.SS = old
        self.assertIn("_UI_VALIDATORS = {\"subsync_track\": _valid_subsync_track}", read_core("daemon.py"))
        self.assertIn("_ss_runner.join(timeout=2.5)", read_core("daemon.py"))

    def test_aiassist_hook_hardening_sources(self):
        ai = read_core("aiassist_hook.js")
        for token in ("function verifyFingerprint(base) {",
                      "log('ERR fingerprint check failed: ' + e);",
                      "var probeBuf = Memory.alloc(16);",
                      "fnText(probeBuf, a);",
                      "var d = probeBuf.readPointer();"):
            self.assertIn(token, ai)
        # 不再依赖 QObject::tr，不再每次 QAction::activate 分配缓冲
        self.assertNotIn("makeTrString", ai)
        self.assertNotIn("?tr@QObject@@", ai)
        self.assertNotIn("var buf = Memory.alloc(16);", ai)
        # agent 每次 attach 前重读功能开关
        agent = read_core("direct_agent.js")
        self.assertIn("let features = readFeatureFlags();", agent)
        self.assertIn("features = readFeatureFlags();\n  const dev = await ensureDevice();", agent)

    def test_subsync_v105_link_precondition_and_move_loop_fix(self):
        """2026-12-31 v1.0.5：普通删除同步需原生链接（GetLinkedItems）+ MoveItems linked=False 防循环。"""
        ss = read_core("subsync.py")
        # 版本号持续递进，这里只校验 VERSION 常量的存在形态（v1.0.5 起）
        self.assertRegex(ss, r"VERSION = '1\.0\.\d+'")
        for token in ("def _linked_to_subtitle(it, sub_track=None):",
                      "linked = it.GetLinkedItems() or []",
                      "def _refresh_links(self, links):",
                      "not linked to subtitle -> skip",
                      "def _sub_linked_to_uids(self, sub_it, uids):",
                      "already moved by native link",
                      "{'startFrame': target}, False)",
                      "if lk is None:"):
            self.assertIn(token, ss)
        # 旧的无链接判断的 MoveItems 调用（默认 moveLinkedItems=True）不得再出现
        self.assertNotIn("MoveItems([it for (_s, it) in lst], {'startFrame': target})", ss)
        self.assertIn("MoveItems([it for (_s, it) in lst], {'startFrame': target}, False)", ss)
        mock = open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                 "test_subsync_mock.py"), encoding="utf-8").read()
        for token in ("T16 ", "T17 ", "T18 ", "T19 ", "T20 ", "tl.calls[0][3] is False"):
            self.assertIn(token, mock)

    def test_subsync_runner_stops_promptly(self):
        import subsync as SS
        r = SS.Runner(log=lambda m: None, get_cfg=lambda: {"subsync": True,
                                                           "subsync_track": ""},
                      events_file=None)
        r.ss.tl_key = None
        # 无 Resolve 连接时 tick 立即返回 None；停线程应在 1 秒内结束
        old_connect = SS.connect
        try:
            SS.connect = lambda log=None: None
            r.start()
            time.sleep(0.3)
            t0 = time.time()
            r.stop()
            r.join(timeout=2.0)
            self.assertFalse(r.is_alive(), "subsync Runner 未在 2 秒内退出")
            self.assertLess(time.time() - t0, 1.5)
        finally:
            SS.connect = old_connect


if __name__ == "__main__":
    unittest.main(verbosity=2)
