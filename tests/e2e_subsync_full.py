# -*- coding: utf-8 -*-
"""字幕联动全量端到端测试（在沙盒时间线上反复验证，daemon 必须在线且 subsync_track=ST1=A1）。

用法：
    runtime\\python.exe -X utf8 tests\\e2e_subsync_full.py [--rounds 3]

沙盒时间线：3 段音频（各 1200 帧，段间留 300 帧空隙，保证平移到空隙时不与其他片段重叠）
+ 10 条字幕（追加 SRT 后逐条 MoveItems 摆位，每条固定 24 帧）。
每个场景新建独立沙盒时间线，操作后等待 daemon 字幕联动线程处理并校验字幕位置，最后删除沙盒。
不会改动原时间线内容；结束时把 config.json 的 subsync_track 恢复为 ST1=A1。
"""
import atexit
import json
import os
import shutil
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CORE = os.path.join(ROOT, 'core')
if _CORE not in sys.path:
    sys.path.insert(0, _CORE)
from subsync import pick_script_lib  # 仅复用 fusionscript.dll 路径探测（环境变量优先），不连接 Resolve

_PD = os.environ.get('PROGRAMDATA') or r'C:\ProgramData'
_RESOLVE_API = os.path.join(_PD, 'Blackmagic Design', 'DaVinci Resolve', 'Support', 'Developer', 'Scripting')
if os.path.isdir(os.path.join(_RESOLVE_API, 'Modules')):
    sys.path.append(os.path.join(_RESOLVE_API, 'Modules'))
os.environ.setdefault('RESOLVE_SCRIPT_API', _RESOLVE_API)
_lib = pick_script_lib()
if _lib:
    os.environ.setdefault('RESOLVE_SCRIPT_LIB', _lib)
try:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
except Exception:
    pass
import DaVinciResolveScript as dvr

# 临时 SRT 放系统临时目录，进程退出时整体清理（不再在 tests/ 下留 _tmp 残留）
_TMPDIR = tempfile.mkdtemp(prefix='asrdirect_e2e_')
atexit.register(shutil.rmtree, _TMPDIR, True)
SRT = os.path.join(_TMPDIR, 'e2e10.srt')
STATE_FLAG = os.path.join(ROOT, 'state', 'subsync_track.set')
STATUS = os.path.join(ROOT, 'state', 'status.lua')
CFG = os.path.join(ROOT, 'config.json')

SUB_DUR = 24          # SRT 每条 800ms @30fps = 24 帧；MoveItems 只改起点，时长保持
A1 = (0, 1199)
A2 = (1500, 2699)
A3 = (3000, 4199)
CLIPS = [A1, A2, A3]
SUB_STARTS = [
    100,    # s1  A1
    1510,   # s2  A2 头部（trim start 区间内 → 整条删）
    1590,   # s3  A2（跨 trim start 边界 1600 → 裁起点）
    1740,   # s4  A2（跨 trim end 边界 1750 → 裁终点）
    1800,   # s5  A2
    2600,   # s6  A2 尾部
    3100,   # s7  A3
    3500,   # s8  A3
    4100,   # s9  A3 尾部
    4300,   # s10 片段之外
]
SUBS_BASE = [(s, s + SUB_DUR) for s in SUB_STARTS]
RESULTS = []


def check(name, cond, detail=''):
    RESULTS.append((name, bool(cond), detail))
    print(('  [PASS] ' if cond else '  [FAIL] ') + name + ((' | ' + detail) if detail else ''))
    return bool(cond)


def log(msg):
    print(msg, flush=True)


def ensure_srt():
    os.makedirs(os.path.dirname(SRT), exist_ok=True)

    def tc(ms):
        return '%02d:%02d:%02d,%03d' % (ms // 3600000, (ms % 3600000) // 60000, (ms % 60000) // 1000, ms % 1000)

    lines = []
    for i in range(len(SUBS_BASE)):
        a = i * 1000
        lines += [str(i + 1), '%s --> %s' % (tc(a), tc(a + 800)), 'e2e%02d' % (i + 1), '']
    with open(SRT, 'w', encoding='utf-8') as f:
        f.write('\n'.join(lines))


def subs_of(tl):
    return [(int(x.GetStart()), int(x.GetEnd())) for x in (tl.GetItemListInTrack('subtitle', 1) or [])]


def clips_of(tl, kind='audio'):
    return [(int(x.GetStart()), int(x.GetEnd())) for x in (tl.GetItemListInTrack(kind, 1) or [])]


def link_clip_with_subs(tl, clip_index, sub_track=1, settle=1.2):
    """v1.0.5：把 audio1 轨第 clip_index 个片段与落在它区间内的字幕一次性原生链接。
    链接/解除链接不改变片段起止帧，等 settle 秒让 daemon 下一拍把链接标记刷进基线。"""
    clip = tl.GetItemListInTrack('audio', 1)[clip_index]
    s, e = int(clip.GetStart()), int(clip.GetEnd())
    subs = [x for x in (tl.GetItemListInTrack('subtitle', sub_track) or [])
            if s <= int(x.GetStart()) < e]
    if not subs:
        return False
    ok = tl.SetClipsLinked([clip] + subs, True)
    time.sleep(settle)
    return ok is True


def wait_for(fn, timeout=6.0, step=0.15):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            if fn():
                return True
        except Exception:
            pass
        time.sleep(step)
    return False


def read_status():
    st = {}
    try:
        with open(STATUS, 'r', encoding='utf-8') as f:
            for ln in f:
                k, _, v = ln.strip().partition('=')
                if k:
                    st[k] = v
    except OSError:
        pass
    return st


def read_cfg():
    try:
        with open(CFG, 'r', encoding='utf-8-sig') as f:
            return json.load(f)
    except Exception:
        return {}


class Ctx(object):
    def __init__(self):
        self.app = dvr.scriptapp('Resolve')
        self.pm = self.app.GetProjectManager()
        self.p = self.pm.GetCurrentProject()
        self.mp = self.p.GetMediaPool()
        self.orig_tl = self.p.GetCurrentTimeline()
        self.orig_tl_name = self.orig_tl.GetName()
        self.mp4 = None
        for c in self.mp.GetRootFolder().GetClipList() or []:
            if (c.GetName() or '').endswith('.mp4'):
                self.mp4 = c
                break
        if not self.mp4:
            raise RuntimeError('media pool 里没有 mp4 素材')
        self.srt_item = None
        for c in self.mp.GetRootFolder().GetClipList() or []:
            n = c.GetName() or ''
            if n.startswith('e2e10'):
                self.srt_item = c
                break
        if not self.srt_item:
            ensure_srt()
            got = self.mp.ImportMedia([SRT]) or []
            if not got:
                raise RuntimeError('导入 e2e10.srt 失败')
            self.srt_item = got[0]
        self.seq = 0

    def make_sandbox(self):
        self.seq += 1
        name = 'E2E_SB_%d_%d' % (int(time.time()) % 100000, self.seq)
        tl = self.mp.CreateEmptyTimeline(name)
        if not tl:
            raise RuntimeError('创建沙盒时间线失败')
        self.p.SetCurrentTimeline(tl)
        time.sleep(0.6)
        for (s, e) in CLIPS:
            r = self.mp.AppendToTimeline([{'mediaPoolItem': self.mp4, 'startFrame': s,
                                           'endFrame': e, 'mediaType': 2, 'trackIndex': 1,
                                           'recordFrame': s}])
            if not r:
                raise RuntimeError('追加音频失败')
            time.sleep(0.25)
        if not self.mp.AppendToTimeline([{'mediaPoolItem': self.srt_item, 'recordFrame': 0}]):
            raise RuntimeError('追加字幕失败')
        time.sleep(0.5)
        items = tl.GetItemListInTrack('subtitle', 1) or []
        if len(items) < len(SUBS_BASE):
            raise RuntimeError('字幕条目不足：%d' % len(items))
        items = items[:len(SUBS_BASE)]
        for it, (s, _e) in zip(items, SUBS_BASE):
            if tl.MoveItems([it], {'startFrame': s}) is not True:
                raise RuntimeError('MoveItems 摆位失败 -> %d' % s)
            time.sleep(0.06)
        time.sleep(0.4)
        got = subs_of(tl)
        if sorted(got) != sorted(SUBS_BASE):
            raise RuntimeError('沙盒字幕摆位与预期不一致：%s' % got)
        got_clips = clips_of(tl)
        if got_clips != CLIPS:
            raise RuntimeError('沙盒片段与预期不一致：%s' % got_clips)
        time.sleep(1.6)   # 等 daemon 检测到时间线切换并建立新基线
        return tl

    def drop_sandbox(self, tl):
        try:
            self.p.SetCurrentTimeline(self.orig_tl)
        except Exception as e:
            log('  切回原时间线失败: %s' % e)
        time.sleep(0.5)
        try:
            self.mp.DeleteTimelines([tl])
        except Exception as e:
            log('  删除沙盒失败: %s' % e)
        time.sleep(0.4)


def scenario(ctx, label, op, expect_fn, timeout=6.0):
    log('\n== %s ==' % label)
    tl = ctx.make_sandbox()
    try:
        op(tl)
        ok = wait_for(lambda: expect_fn(subs_of(tl)), timeout=timeout)
        got = subs_of(tl)
        check(label, ok, 'subs=%s' % got)
        return got
    finally:
        ctx.drop_sandbox(tl)


def main():
    rounds = 3
    if '--rounds' in sys.argv:
        rounds = max(1, int(sys.argv[sys.argv.index('--rounds') + 1]))
    ctx = Ctx()
    log('原时间线: %s' % ctx.orig_tl_name)
    base = list(SUBS_BASE)
    try:
        # ---- 0. 绑定状态与选项发布 ----
        log('\n== 0. 面板选项与绑定状态 ==')
        st = read_status()
        check('0a status.subsync_track=ST1=A1', st.get('subsync_track') == 'ST1=A1', repr(st.get('subsync_track')))
        check('0b status.subsync_opts 以 off| 开头', st.get('subsync_opts', '').startswith('off|'),
              repr(st.get('subsync_opts')))

        # ---- 1. 平移 +150：A2 区间内 5 条字幕整体 +150 ----
        moved = [(a + 150, b + 150) if A2[0] <= a < A2[1] else (a, b) for (a, b) in base]

        def op_move(tl):
            a2 = tl.GetItemListInTrack('audio', 1)[1]
            r = a2.SetPosition({'trackIndex': 1, 'startFrame': A2[0] + 150}, True)
            log('  SetPosition -> %s, clips=%s' % (r, clips_of(tl)))
        scenario(ctx, 'R1 平移 A2 +150 → A2 内 5 条字幕 +150', op_move,
                 lambda s: sorted(s) == sorted(moved))

        # ---- 2. 裁剪终点：A3 尾裁 100 帧 → 尾部字幕删除 ----
        exp2 = [x for x in base if x != (4100, 4100 + SUB_DUR)]

        def op_trim_end(tl):
            a3 = tl.GetItemListInTrack('audio', 1)[2]
            r = a3.SetEnd(A3[1] - 100, False, True)
            log('  SetEnd -> %s, clips=%s' % (r, clips_of(tl)))
        scenario(ctx, 'R2 裁剪 A3 终点 -100 → s9 删除', op_trim_end,
                 lambda s: sorted(s) == sorted(exp2))

        # ---- 3. 裁剪起点：A2 头裁 100 帧 → s2 删除、s3 裁起点到 1600 ----
        exp3 = [(a, b) for (a, b) in base if (a, b) != (1510, 1510 + SUB_DUR)]
        exp3 = [(1600, 1590 + SUB_DUR) if (a, b) == (1590, 1590 + SUB_DUR) else (a, b) for (a, b) in exp3]

        def op_trim_start(tl):
            a2 = tl.GetItemListInTrack('audio', 1)[1]
            r = a2.SetStart(A2[0] + 100, False, True)
            log('  SetStart -> %s, clips=%s' % (r, clips_of(tl)))
        scenario(ctx, 'R3 裁剪 A2 起点 +100 → s2 删除、s3(1590,1614) 裁到 (1600,1614)', op_trim_start,
                 lambda s: sorted(s) == sorted(exp3))

        # ---- 4. 裁剪终点穿过字幕：A2 尾裁到 1750 → s4 裁终点、s5/s6 删除 ----
        exp4 = [(a, b) for (a, b) in base if (a, b) not in ((1800, 1800 + SUB_DUR), (2600, 2600 + SUB_DUR))]
        exp4 = [(1740, 1750) if (a, b) == (1740, 1740 + SUB_DUR) else (a, b) for (a, b) in exp4]

        def op_trim_cross(tl):
            a2 = tl.GetItemListInTrack('audio', 1)[1]
            r = a2.SetEnd(1750, False, True)
            log('  SetEnd -> %s, clips=%s' % (r, clips_of(tl)))
        scenario(ctx, 'R4 裁剪 A2 终点到 1750 → s4 裁到 (1740,1750)、s5/s6 删除', op_trim_cross,
                 lambda s: sorted(s) == sorted(exp4))

        # ---- 5. 普通删除（留空隙）：删除 A2 → 区间内 5 条字幕删除、其余不动 ----
        exp5 = [(a, b) for (a, b) in base if not (A2[0] <= a < A2[1])]

        def op_plain_delete(tl):
            a2 = tl.GetItemListInTrack('audio', 1)[1]
            lk = link_clip_with_subs(tl, 1)   # v1.0.5：删除同步需片段与字幕原生链接
            log('  SetClipsLinked(a2, subs) -> %s' % lk)
            r = tl.DeleteClips([a2], False)
            log('  DeleteClips(False) -> %s, clips=%s' % (r, clips_of(tl)))
        scenario(ctx, 'R5 普通删除 A2（已链接字幕）→ [1500,2700) 内 5 条字幕删除、其余保留', op_plain_delete,
                 lambda s: sorted(s) == sorted(exp5))

        # ---- 5b. 普通删除未链接片段（v1.0.5 前提）：字幕不动 ----
        def op_plain_delete_unlinked(tl):
            a2 = tl.GetItemListInTrack('audio', 1)[1]
            r = tl.DeleteClips([a2], False)
            log('  DeleteClips(False) 未链接 -> %s, clips=%s' % (r, clips_of(tl)))
        scenario(ctx, 'R5b 普通删除 A2（未与字幕链接）→ 字幕全部保留', op_plain_delete_unlinked,
                 lambda s: sorted(s) == sorted(base))

        # ---- 6. 波纹删除：原生同步处理，daemon 只记录跳过、不二次删 ----
        log('\n== R6 波纹删除 A2 ==')
        tl = ctx.make_sandbox()
        try:
            a2 = tl.GetItemListInTrack('audio', 1)[1]
            r = tl.DeleteClips([a2], True)
            log('  DeleteClips(True) -> %s' % r)
            time.sleep(2.5)
            got = subs_of(tl)
            log('  clips=%s' % clips_of(tl))
            log('  subs=%s' % got)
            check('R6a 波纹删除后 A1 字幕保留', (100, 100 + SUB_DUR) in got, 'subs=%s' % got)
            check('R6b 波纹删除后 A2 区间原字幕不残留',
                  all(x not in got for x in [(1510, 1510 + SUB_DUR), (1590, 1590 + SUB_DUR),
                                             (1740, 1740 + SUB_DUR), (1800, 1800 + SUB_DUR),
                                             (2600, 2600 + SUB_DUR)]),
                  'subs=%s' % got)
            check('R6c 波纹删除后字幕数未异常归零', len(got) >= 4, 'subs=%s' % got)
        finally:
            ctx.drop_sandbox(tl)

        # ---- 7. 新增/插入片段：保守跳过，字幕不动 ----
        log('\n== R7 追加新片段 → 保守跳过 ==')
        tl = ctx.make_sandbox()
        try:
            r = ctx.mp.AppendToTimeline([{'mediaPoolItem': ctx.mp4, 'startFrame': 6000,
                                          'endFrame': 7199, 'mediaType': 2, 'trackIndex': 1,
                                          'recordFrame': 4500}])
            log('  AppendToTimeline -> %s' % bool(r))
            time.sleep(2.5)
            got = subs_of(tl)
            check('R7 新增片段后字幕不变', sorted(got) == sorted(base), 'subs=%s' % got)
        finally:
            ctx.drop_sandbox(tl)

        # ---- 8. 绑定切换（面板标记文件 subsync_track.set） ----
        log('\n== R8 绑定切换（面板标记文件 subsync_track.set） ==')
        tl = ctx.make_sandbox()
        try:
            with open(STATE_FLAG, 'w', encoding='utf-8') as f:
                f.write('off')
            ok = wait_for(lambda: read_status().get('subsync_track') == '' and
                          str(read_cfg().get('subsync_track')) == '', timeout=6)
            check('R8a 写 off 标记 → daemon 落盘为空（绑定关闭）', ok,
                  'status=%r cfg=%r' % (read_status().get('subsync_track'), read_cfg().get('subsync_track')))
            a2 = tl.GetItemListInTrack('audio', 1)[1]
            r = a2.SetPosition({'trackIndex': 1, 'startFrame': 1650}, True)
            log('  绑定关闭后平移 A2 -> %s' % r)
            time.sleep(2.2)
            got = subs_of(tl)
            check('R8b 绑定关闭时平移片段 → 字幕不动（旧模式不处理平移）',
                  sorted(got) == sorted(base), 'subs=%s' % got)
            with open(STATE_FLAG, 'w', encoding='utf-8') as f:
                f.write('ST1=A1')
            ok = wait_for(lambda: read_status().get('subsync_track') == 'ST1=A1' and
                          str(read_cfg().get('subsync_track')) == 'ST1=A1', timeout=6)
            check('R8c 写 ST1=A1 标记 → daemon 恢复绑定', ok,
                  'status=%r cfg=%r' % (read_status().get('subsync_track'), read_cfg().get('subsync_track')))
            time.sleep(1.2)
            a2 = tl.GetItemListInTrack('audio', 1)[1]
            r = a2.SetPosition({'trackIndex': 1, 'startFrame': 1800}, True)
            log('  恢复绑定后平移 A2 到 1800 -> %s' % r)
            exp_after = [(a + 150, b + 150) if 1650 <= a < 2850 else (a, b) for (a, b) in base]
            ok = wait_for(lambda: sorted(subs_of(tl)) == sorted(exp_after), timeout=6)
            check('R8d 恢复绑定后平移再次联动（A2 1650→1800，+150）', ok, 'subs=%s' % subs_of(tl))
        finally:
            try:
                if os.path.exists(STATE_FLAG):
                    with open(STATE_FLAG, 'w', encoding='utf-8') as f:
                        f.write('ST1=A1')
            except OSError:
                pass
            wait_for(lambda: read_status().get('subsync_track') == 'ST1=A1', timeout=5)
            ctx.drop_sandbox(tl)

        # ---- 9. 重复可靠性：平移 / 普通删除 / 裁剪 多轮反复 ----
        for rnd in range(1, rounds + 1):
            d = 100 * rnd
            scenario(ctx, 'R9.%d 平移 A2 +%d' % (rnd, d),
                     lambda tl, d=d: tl.GetItemListInTrack('audio', 1)[1].SetPosition(
                         {'trackIndex': 1, 'startFrame': A2[0] + d}, True),
                     lambda s, d=d: sorted(s) == sorted(
                         [(a + d, b + d) if A2[0] <= a < A2[1] else (a, b) for (a, b) in base]))
            scenario(ctx, 'R9.%d 普通删除 A2' % rnd,
                     lambda tl: (link_clip_with_subs(tl, 1), tl.DeleteClips([tl.GetItemListInTrack('audio', 1)[1]], False))[1],
                     lambda s: sorted(s) == sorted(exp5))
            scenario(ctx, 'R9.%d 裁剪 A3 终点 -100' % rnd,
                     lambda tl: tl.GetItemListInTrack('audio', 1)[2].SetEnd(A3[1] - 100, False, True),
                     lambda s: sorted(s) == sorted(exp2))

        # ---- 10. v1.0.5 循环修复：原生链接片段整体拖动 → 字幕只随动一次、不循环 ----
        log('\n== R10 链接片段整体拖动 +30 → 字幕只 +30 一次、不循环 ==')
        tl = ctx.make_sandbox()
        try:
            lk = link_clip_with_subs(tl, 1)
            log('  SetClipsLinked(a2, subs) -> %s' % lk)
            a2 = tl.GetItemListInTrack('audio', 1)[1]
            r = a2.SetPosition({'trackIndex': 1, 'startFrame': A2[0] + 30}, True)
            log('  SetPosition(A2, +30, moveLinkedItems=True) -> %s' % r)
            exp10 = sorted([(a + 30, b + 30) if A2[0] <= a < A2[1] else (a, b) for (a, b) in base])
            time.sleep(2.5)
            got1 = subs_of(tl)
            time.sleep(1.5)
            got2 = subs_of(tl)
            check('R10a 链接片段整体 +30：字幕恰好 +30 一次', sorted(got1) == exp10, 'subs=%s' % got1)
            check('R10b 2.5s 后字幕位置不再变化（无循环移动）', sorted(got2) == exp10, 'after=%s' % got2)
        finally:
            ctx.drop_sandbox(tl)
    finally:
        try:
            ctx.p.SetCurrentTimeline(ctx.orig_tl)
        except Exception:
            pass
        time.sleep(0.5)
        for c in ctx.mp.GetRootFolder().GetClipList() or []:
            if (c.GetName() or '').startswith('e2e10'):
                try:
                    ctx.mp.DeleteClips([c])
                except Exception as e:
                    log('清理测试 srt 失败: %s' % e)
        try:
            for i in range(ctx.p.GetTimelineCount(), 0, -1):
                t = ctx.p.GetTimelineByIndex(i)
                if t and (t.GetName() or '').startswith('E2E_SB_'):
                    ctx.mp.DeleteTimelines([t])
        except Exception:
            pass
        try:
            if str(read_cfg().get('subsync_track') or '') != 'ST1=A1':
                with open(STATE_FLAG, 'w', encoding='utf-8') as f:
                    f.write('ST1=A1')
                wait_for(lambda: read_status().get('subsync_track') == 'ST1=A1', timeout=5)
        except OSError:
            pass
    fails = [r for r in RESULTS if not r[1]]
    log('\n================ 汇总：%d 项，通过 %d，失败 %d ================' %
        (len(RESULTS), len(RESULTS) - len(fails), len(fails)))
    for name, ok, detail in fails:
        log('  FAIL: %s | %s' % (name, detail))
    return 1 if fails else 0


if __name__ == '__main__':
    sys.exit(main())
