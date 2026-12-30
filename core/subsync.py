# -*- coding: utf-8 -*-
"""subsync.py — AsrDirect 字幕联动模块 (v1.0.6，已并入 daemon 守护进程)

作用：把指定字幕轨（STn）的字幕条目与指定片段轨（A m / V m）的片段建立显式绑定，
并在 daemon 线程里轮询时间线、按片段变化同步字幕（全程联动）：

  v1.0.5 删除同步前提（2026-12-31）：只有「被删片段已与目标字幕轨的字幕原生链接
  （链接片段）」时，普通删除才同步删除/裁剪区间内字幕；未链接则跳过并记日志。
    · 链接状态用 TimelineItem.GetLinkedItems() 读取（探针实测：链接后视频/音频片段的
      返回列表含 ['subtitle', N]，未链接为空；每次调用约 0.33ms）；
    · 删除后再读旧片段引用会返回 None，所以链接标记随每拍片段读取一起刷新并记在
      基线里（链接/解除链接不改变起止帧，否则基线只在区间变化时重建会漏掉）；
    · 只约束「普通删除」；平移、裁剪（apply_sync 的 trim 路径）仍按原规则。
    · 探针实测（21.2.2）：原生「链接片段」可以把字幕和视频/音频片段链接；链接一组新
      对象会替换原有链接关系（v1↔a1 被 v1↔s1 取代）；原生普通删除不会删已链接字幕
      （仍由本模块按区间语义删除）。

  v1.0.3 整体移动/拖动期间的干扰再降一档（2026-12-31）：
    · pending 期间只记区间、不读 uid（每拍 9 次调用 ≈5ms，原 13 次 ≈8ms），结算时才读一次 uid；
    · pending（等待稳定）期间 0.2s 一拍；若 pending 连续变化超过 0.6s（判定为拖动中）→ 0.35s；
    · _subs_selected 两端各抽样最多 8 项，全选 500+ 条时 1~3 次调用即可判定，省掉松手后 ~200ms 冻结。

  v1.0.2 进一步降低空闲轮询对 UI 的干扰（2026-12-31）：
    · 空闲退避：无变化 3s 后 0.6s 一拍、15s 后 1.0s 一拍；有变化立即回 0.12s 快拍；
    · 每拍调用精简：先只读锚定轨片段 GetStart/GetEnd（4 片段=8 次），区间没变直接返回，
      不再每拍读 4 次 GetUniqueId（14 → 10 次/拍）；区间变化才补读 uid 做分类。

  v1.0.1 优化与防误删（2026-12-31）：
    · 空闲降频：无变化时 IDLE_INTERVAL(0.35s) 一拍，检测到变化后 ACTIVE_WINDOW(2s) 内
      回到 POLL_INTERVAL(0.12s) 快拍，降低跨进程脚本 API 对 UI 的干扰；
    · 轨道数缓存：_publish_opts 每 OPTS_TTL(2s) 才查一次 GetTrackCount；
    · 变化稳定化（防抖）：锚定轨变化后要连续稳定 SETTLE_TIME(0.3s) 才分类处理，
      拖动/多选整体移动等中间态不会触发删/裁/搬；
    · 选中态短路：锚定片段移动时若字幕条目也在选中态（用户整体选字幕+视频拖动），
      Resolve 原生会带走字幕 → 跳过 MoveItems（不重复搬、不卡）；
    · 字幕读取减半：_shift_subs 只读 GetStart；apply_sync 先读 GetStart，
      仅对 start < max(区间终点) 的字幕再读 GetEnd。
    教训（v1.0.0 实测）：全选字幕+视频整体移动时，Resolve 会分多步更新片段轨，
    轮询把中间态误判成 trim / plain delete → apply_sync 误删字幕。

  绑定方式（显式指定，不猜轨道）：
    config.json 的 subsync_track，格式 "ST1=A1" / "ST1=V1"；空或 "off" = 不绑定。
    面板按钮写 state/subsync_track.set 切换，daemon 落盘。
    ★ 不用 Resolve 原生链接（Timeline.SetClipsLinked）来绑字幕：
      实测原生「链接」后 trim 片段会把链接字幕按相同 delta 裁剪（不是裁到边界），
      且字幕被裁到 <15 帧时整次 trim 被拒绝（导致片段无法正常裁剪）；原生普通删除
      也不删链接字幕。所以绑定与联动全部由本模块按区间语义处理。

  轮询 diff（绑定模式下；只读锚定轨片段，很便宜。空闲 0.35s 一拍、变化后 0.12s 快拍，
  且锚定轨变化后要稳定 0.3s 才处理）：
    对比锚定轨（A m / V m）前后两次片段集合（uniqueId → 起止帧）：
      · 平移（同 uid、同长度、起点变化）→ 把落在旧区间 [旧起, 旧止) 内的字幕条目
        用 Timeline.MoveItems 整体平移相同 delta（实测 410 条 136ms；逐条 SetPosition 要 30 秒）；
      · 裁剪（同 uid、长度变化）→ 被裁掉区间 = [旧起, 新起) ∪ [新止, 旧止)，
        走 apply_sync 删除/裁剪区间内字幕（裁到边界，不是等量 delta）；变长不处理；
      · 普通删除（片段消失，且其它片段无平移/无新片段）→ 仅对「与目标字幕轨原生链接」
        的片段，按 apply_sync 删/裁其旧区间内字幕；未链接的片段跳过并记日志；
      · 波纹删除（片段消失 + 其余片段平移）→ 原生 Resolve 已同步删除/裁剪/前移字幕，跳过；
      · 分割（Ctrl+B）/替换（片段消失但区间被新片段覆盖）→ 跳过，字幕不动；
      · 新增/粘贴/插入（只有新片段，或新片段 + 平移）→ 保守跳过（不猜）。

  字幕区间同步规则（apply_sync）：
    区间 R = [a, b)（被删/被裁掉的区间；多段时合并）
      - 字幕完全落在 R 内            → 整条删除
      - 字幕左段与 R 相交（s<a<e<=b）→ 结束帧裁到 a，保留左段
      - 字幕右段与 R 相交（a<=s<b<e）→ 起始帧裁到 b，保留右段
      - 字幕横跨整个 R（s<a<b<e）    → 保留左段（结束帧裁到 a），右段丢弃（脚本 API 无法新建字幕）
      - 其它字幕原位不动。

  未绑定模式（subsync_track 为空）：保留 v0.1.4 旧行为 —— 只处理普通删除：
    hook 事件（plain/ripple）+ 选中片段快照；不处理平移/裁剪。
    v1.0.5 起同样要求：只有选中的片段与字幕原生链接，普通删除才同步删字幕。

数据流（合并进 daemon 后）：
  aiassist_hook.js（Frida）--事件--> direct_agent.js --追加--> state/subsync.events.jsonl
  daemon.py 的 Runner 线程 --增量读--> SubSync.on_event()（未绑定模式用）/ SubSync.tick()（轮询）

与 Resolve 的交互全部走官方脚本 API（DaVinciResolveScript），只修改字幕轨。
"""
import os
import re
import sys
import json
import time
import threading

VERSION = '1.0.6'


def pick_script_lib():
    """fusionscript.dll 路径：环境变量 RESOLVE_SCRIPT_LIB 优先，其次在常见安装位置
    （resolve_io.LIB_CANDIDATES）里找第一个实际存在的文件；都找不到返回空串。"""
    env = (os.environ.get('RESOLVE_SCRIPT_LIB') or '').strip()
    if env:
        return env
    try:
        here = os.path.dirname(os.path.abspath(__file__))
        if here not in sys.path:
            sys.path.insert(0, here)
        import resolve_io
        for p in getattr(resolve_io, 'LIB_CANDIDATES', []) or []:
            if os.path.isfile(p):
                return p
    except Exception:
        pass
    return ''


_PD = os.environ.get('PROGRAMDATA') or r'C:\ProgramData'
SCRIPT_MODULES = os.path.join(_PD, 'Blackmagic Design', 'DaVinci Resolve',
                              'Support', 'Developer', 'Scripting', 'Modules')
SCRIPT_API = os.path.join(_PD, 'Blackmagic Design', 'DaVinci Resolve',
                          'Support', 'Developer', 'Scripting')
SCRIPT_LIB = pick_script_lib()
if os.path.isdir(SCRIPT_MODULES):
    sys.path.append(SCRIPT_MODULES)
os.environ.setdefault('RESOLVE_SCRIPT_API', SCRIPT_API)
if SCRIPT_LIB:
    os.environ.setdefault('RESOLVE_SCRIPT_LIB', SCRIPT_LIB)

POLL_INTERVAL = 0.12      # 变化后快拍间隔（秒）
IDLE_INTERVAL = 0.35      # 刚空闲时的轮询间隔（秒）
IDLE_INTERVAL_MID = 0.6   # 空闲 IDLE_MID_AFTER 秒后
IDLE_INTERVAL_MAX = 1.0   # 空闲 IDLE_MAX_AFTER 秒后
IDLE_MID_AFTER = 3.0
IDLE_MAX_AFTER = 15.0
SETTLE_TIME = 0.30        # 锚定轨变化后需保持稳定多久才处理（秒，防抖）
PENDING_INTERVAL = 0.2    # 等待稳定（pending）期间的轮询间隔（秒）
PENDING_INTERVAL_SLOW = 0.35  # pending 连续变化超过 DRAG_SLOW_AFTER 秒（拖动中）后的间隔
DRAG_SLOW_AFTER = 0.6
ACTIVE_WINDOW = 3.0       # 处理/等待变化后保持快拍的时长（秒）
OPTS_TTL = 2.0            # 轨道数（面板选项）缓存刷新间隔（秒）
SEL_FRESH = 5.0           # 选中快照有效期（秒，未绑定模式）
HOOK_GUARD = 1.0          # hook 事件与轮询兜底去重窗口（秒，未绑定模式）
POLL_GUARD = 2.0          # 刚处理过事件后，轮询兜底忽略窗口（秒，未绑定模式）
EVENT_STALE_MS = 15000    # 超过这个毫秒数的旧事件（守护没运行期间积压的）直接丢弃

_APP = None               # 缓存的 Resolve 应用对象（避免每次轮询重新 scriptapp 连接）
LAST_REASON = ''          # 最近一次 connect() 失败的具体原因（写日志用，不再静默等待）

# 给面板用：可选绑定列表（off|ST1=A1|ST1=V1...）；daemon._pub 会写进 status.lua
UI = {'opts': 'off|ST1=A1|ST1=V1'}


def _default_log(msg):
    try:
        sys.stdout.write('[%s] %s\n' % (time.strftime('%H:%M:%S'), msg))
        sys.stdout.flush()
    except Exception:
        pass


def parse_binding(val):
    """解析 "ST1=A1" -> (字幕轨号, 'audio'|'video', 片段轨号)；空/off/非法 -> None。"""
    s = str(val or '').strip().upper().replace(' ', '')
    if not s or s == 'OFF':
        return None
    m = re.match(r'^ST(\d+)=([AV])(\d+)$', s)
    if not m:
        return None
    sub_t = int(m.group(1))
    clip_t = int(m.group(3))
    # 轨道号上限 99：面板标记文件/配置可被外部写入，拒绝离谱取值（真实时间线不可能有 100+ 轨）
    if not (1 <= sub_t <= 99 and 1 <= clip_t <= 99):
        return None
    return (sub_t, 'audio' if m.group(2) == 'A' else 'video', clip_t)


def valid_binding_str(val):
    """面板/配置里允许的取值：off / 空 / 合法 STn=Xm。"""
    s = str(val or '').strip()
    if s == '' or s.lower() == 'off':
        return True
    return parse_binding(s) is not None


def binding_label(val):
    b = parse_binding(val)
    if not b:
        return '关'
    return 'ST%d↔%s%d' % (b[0], 'A' if b[1] == 'audio' else 'V', b[2])


def _get_app(log=None):
    """获取（并缓存）Resolve 应用对象；失败返回 None 并把原因写进 LAST_REASON。"""
    global _APP, LAST_REASON
    if _APP is not None:
        return _APP
    try:
        import DaVinciResolveScript as dvr
    except Exception as e:
        LAST_REASON = '导入 DaVinciResolveScript 失败：%s' % e
        (log or _default_log)('ERR import DaVinciResolveScript: %s' % e)
        return None
    try:
        _APP = dvr.scriptapp('Resolve')
    except Exception as e:
        _APP = None
        LAST_REASON = 'scriptapp 抛异常：%s: %s' % (type(e).__name__, e)
        return None
    if _APP is None:
        LAST_REASON = ('scriptapp("Resolve") 返回 None：Resolve 未运行，或 首选项 → 系统 → 常规 → '
                       '「外部脚本使用」未设为「本地」（改完必须重启 Resolve）')
    return _APP


def connect(log=None):
    """返回当前项目当前时间线；Resolve 未就绪/未打开项目时返回 None（原因写入 LAST_REASON）。"""
    global _APP, LAST_REASON
    r = _get_app(log)
    if not r:
        return None
    try:
        p = r.GetProjectManager().GetCurrentProject()
        if not p:
            LAST_REASON = 'Resolve 已连接，但当前没有打开的项目'
            return None
        tl = p.GetCurrentTimeline()
        if not tl:
            LAST_REASON = '当前项目没有打开的时间线'
            return None
        LAST_REASON = ''
        return tl
    except Exception as e:
        # Resolve 可能已重启，缓存句柄失效：丢弃，下次重新获取
        _APP = None
        LAST_REASON = '脚本句柄失效（Resolve 可能已重启）：%s: %s' % (type(e).__name__, e)
        return None


def merge_ranges(ranges):
    """合并/去重区间（相邻或重叠合并）"""
    rs = sorted((int(a), int(b)) for a, b in ranges if int(b) > int(a))
    out = []
    for a, b in rs:
        if out and a <= out[-1][1]:
            if b > out[-1][1]:
                out[-1][1] = b
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


class SubSync(object):
    def __init__(self, log=None):
        self.log = log or _default_log
        self.tl_key = None
        self.sel = None          # 未绑定模式：(ts, ranges, sigs, items, links) 最近一次非空选中快照
        self.vid = None          # 未绑定模式：(end_frame, tuple((track, start, end), ...)) 视频轨快照
        self.clips = None        # 绑定模式：锚定轨片段基线 {uid: (start, end, linked_to_sub)}
        self._clip_ranges = None # 绑定模式：基线区间（轨道顺序的 (start, end) 元组，每拍先读它）
        self._clip_uids = None   # 绑定模式：与基线区间同序的 uid（区间不变时刷新链接标记用）
        self.pending = None      # 绑定模式：等待稳定的区间元组（防抖；不存 uid）
        self.pending_since = 0.0 # pending 最近一次变化的时间（稳定计时）
        self.pending_first = 0.0 # pending 首次出现的时间（判断是否在拖动）
        self.active_until = 0.0  # 在此之前保持快拍
        self.last_active = 0.0   # 最近一次检测到变化/处理的时间（空闲退避计时）
        self.bind = None         # 当前绑定 (sub_t, clip_type, clip_idx) 或 None
        self.last_handled = 0.0
        self.last_err_log = 0.0
        self.last_wait_log = 0.0
        self._opts_t = 0.0       # 上次刷新面板选项（轨道数）的时间
        self.stop_ev = None      # Runner 传入：退出时能立刻打断内部 sleep/等待

    def _sleep(self, sec):
        ev = self.stop_ev
        if ev is not None:
            ev.wait(sec)
        else:
            time.sleep(sec)

    def _stopping(self):
        ev = self.stop_ev
        return bool(ev is not None and ev.is_set())

    # ---------------- Resolve 访问 ----------------
    def _tl(self):
        tl = connect(self.log)
        if tl is None:
            if time.time() - self.last_wait_log > 30:
                self.last_wait_log = time.time()
                self.log('subsync: waiting for Resolve project/timeline ... (%s)' % (LAST_REASON or 'unknown'))
            return None
        return tl

    def _tl_key(self, tl):
        try:
            return tl.GetUniqueId()
        except Exception:
            return tl.GetName()

    def _err(self, msg):
        now = time.time()
        if now - self.last_err_log > 5:
            self.last_err_log = now
            self.log('ERR subsync %s' % msg)

    # ---------------- v1.0.5：原生「链接片段」判定 ----------------
    @staticmethod
    def _linked_to_subtitle(it, sub_track=None):
        """该时间线条目是否与字幕条目原生链接（sub_track=None 表示任意字幕轨）。
        读失败一律返回 False（保守：宁可不同步删字幕，也不误删）。"""
        try:
            linked = it.GetLinkedItems() or []
        except Exception:
            return False
        for x in linked:
            try:
                ti = x.GetTrackTypeAndIndex()
                if ti and str(ti[0]).lower() == 'subtitle':
                    if sub_track is None or int(ti[1]) == int(sub_track):
                        return True
            except Exception:
                pass
        return False

    # ---------------- 旧快照 / 工具（未绑定模式 + hook 事件用） ----------------
    def _snapshot(self, tl):
        sel = tl.GetSelectedClips() or []
        items = tuple((int(it.GetStart()), int(it.GetEnd())) for it in sel)
        ranges = merge_ranges(items)
        sigs = [(it.GetName(), int(it.GetDuration())) for it in sel]
        # links: 与 items 同序；字幕条目本身记 None（不参与「片段→字幕」删除），其余为是否链接字幕
        links = tuple(None if self._is_sub_item(it) else self._linked_to_subtitle(it, None) for it in sel)
        vid = []
        nv = tl.GetTrackCount('video') or 0
        for t in range(1, nv + 1):
            for it in (tl.GetItemListInTrack('video', t) or []):
                vid.append((t, int(it.GetStart()), int(it.GetEnd())))
        vid.sort()
        return ranges, sigs, (int(tl.GetEndFrame()), tuple(vid)), items, links

    @staticmethod
    def trim_regions(prev_items, prev_sigs, cur_items, cur_sigs):
        """对比前后两次选中片段区间，返回 trim（只改一端）被裁掉的区间；平移/变长不算。"""
        if not prev_items or len(prev_items) != len(cur_items):
            return []
        if [n for (n, _d) in prev_sigs] != [n for (n, _d) in cur_sigs]:
            return []
        regs = []
        for (a0, b0), (a1, b1) in zip(prev_items, cur_items):
            if a1 == a0 and b1 == b0:
                continue
            if a1 > a0 and b1 == b0:
                regs.append((a0, a1))            # 起点右移：左边被裁掉
            elif b1 < b0 and a1 == a0:
                regs.append((b1, b0))            # 终点左移：右边被裁掉
            elif a1 > a0 and b1 < b0:
                regs.append((a0, a1))
                regs.append((b1, b0))
            # 其余（两端等量平移 / 变长 / 反向）不当作 trim
        return merge_ranges(regs)

    @staticmethod
    def video_covers(tl, ranges):
        """ranges 是否仍被视频轨片段覆盖（未绑定模式的分割识别）。"""
        try:
            nv = tl.GetTrackCount('video') or 0
            for t in range(1, nv + 1):
                for it in (tl.GetItemListInTrack('video', t) or []):
                    s = int(it.GetStart())
                    e = int(it.GetEnd())
                    for (a, b) in ranges:
                        if s < b and e > a:
                            return True
        except Exception:
            return False
        return False

    # ---------------- 面板选项 ----------------
    def _publish_opts(self, tl):
        """把当前时间线可选的 STn=Xm 组合写进 UI（面板按钮据此循环）。"""
        try:
            ns = tl.GetTrackCount('subtitle') or 0
            na = tl.GetTrackCount('audio') or 0
            nv = tl.GetTrackCount('video') or 0
        except Exception:
            return
        opts = ['off']
        for st in range(1, ns + 1):
            for a in range(1, na + 1):
                opts.append('ST%d=A%d' % (st, a))
            for v in range(1, nv + 1):
                opts.append('ST%d=V%d' % (st, v))
        UI['opts'] = '|'.join(opts)

    # ---------------- 每轮 tick（daemon 线程按 POLL_INTERVAL / IDLE_INTERVAL 调） ----------------
    def tick(self, cfg, enabled=True):
        if not enabled:
            return
        bind = parse_binding(cfg.get('subsync_track'))
        tl = self._tl()
        if tl is None:
            return
        key = self._tl_key(tl)
        if key != self.tl_key:
            self.tl_key = key
            self.sel = None
            self.vid = None
            self.clips = None
            self._clip_ranges = None
            self._clip_uids = None
            self.pending = None
            self.bind = bind
            self._opts_t = 0.0
            self.last_active = time.time()
            self.active_until = time.time() + ACTIVE_WINDOW
            self._publish_opts(tl)
            self._opts_t = time.time()
            self.log('subsync: timeline switched -> %s (binding=%s)'
                     % (key, binding_label(cfg.get('subsync_track'))))
            return
        now = time.time()
        if now - self._opts_t > OPTS_TTL:
            self._publish_opts(tl)
            self._opts_t = now
        if self.bind != bind:
            self.bind = bind
            self.clips = None
            self._clip_ranges = None
            self._clip_uids = None
            self.pending = None
            self.vid = None
            self.sel = None
            self.last_active = now
            self.log('subsync: binding -> %s' % binding_label(cfg.get('subsync_track')))
        if bind:
            self.poll_bound(tl, bind)
        else:
            self.poll_legacy(tl)

    def next_wait(self):
        """Runner 用：等待稳定/刚处理完时保持快拍；拖动中放慢；空闲越久越慢（退避）。"""
        now = time.time()
        if self.pending is not None:
            if now - self.pending_first > DRAG_SLOW_AFTER:
                return PENDING_INTERVAL_SLOW   # 连续变化中（拖动）：0.35s
            return PENDING_INTERVAL            # 等待稳定：0.2s
        if now < self.active_until:
            return POLL_INTERVAL
        idle = now - self.last_active
        if idle < IDLE_MID_AFTER:
            return IDLE_INTERVAL
        if idle < IDLE_MAX_AFTER:
            return IDLE_INTERVAL_MID
        return IDLE_INTERVAL_MAX

    def _read_clips(self, items, ranges, links):
        """把锚定轨片段读成 {uid: (start, end, linked_to_sub)}（只在区间变化/建基线时调用，省掉每拍 GetUniqueId）。
        同时返回与 items 同序的 uid 元组，供区间不变时按顺序刷新链接标记。"""
        cur = {}
        uids = []
        for idx, it in enumerate(items):
            r = ranges[idx]
            uid = None
            try:
                uid = it.GetUniqueId()
            except Exception:
                uid = None
            uids.append(uid)
            if r is None or uid is None:
                continue
            lk = bool(links[idx]) if (links is not None and idx < len(links)) else False
            cur[uid] = (r[0], r[1], lk)
        return cur, tuple(uids)

    def _refresh_links(self, links):
        """区间没变时刷新基线的链接标记（链接/解除链接不改变起止帧，不重建基线、不读 uid）。"""
        if not self.clips or not self._clip_uids or len(self._clip_uids) != len(links):
            return
        for i, uid in enumerate(self._clip_uids):
            if uid is None:
                continue
            rec = self.clips.get(uid)
            if rec is None or len(rec) < 2:
                continue
            old_lk = bool(rec[2]) if len(rec) >= 3 else False
            lk = bool(links[i])
            if old_lk != lk:
                self.clips[uid] = (rec[0], rec[1], lk)

    # ---------------- 绑定模式：轮询 diff（平移 / 裁剪 / 删除） ----------------
    def poll_bound(self, tl, bind):
        sub_t, ctype, cidx = bind
        try:
            raw_items = tl.GetItemListInTrack(ctype, cidx)
        except Exception as e:
            self._err('read clips: %s' % e)
            return
        if raw_items is None:
            # 脚本 API 在 Resolve 切换工程/忙时可能返回 None：不能把 None 当成「片段全被删」
            self._err('read clips returned None -> skip tick (API not ready)')
            return
        items = raw_items
        ranges = []
        for it in items:
            try:
                ranges.append((int(it.GetStart()), int(it.GetEnd())))
            except Exception:
                ranges.append(None)
        ranges = tuple(ranges)
        if any(r is None for r in ranges):
            # 有片段读区间失败：本拍数据不完整，跳过（避免误判成删除/裁剪）
            self._err('some clip ranges unreadable -> skip tick')
            return
        # v1.0.5：每拍刷新链接标记（每项一次 GetLinkedItems，约 0.33ms；链接不改变区间）
        links = tuple(self._linked_to_subtitle(it, sub_t) for it in items)
        now = time.time()
        if self.pending is None:
            if self.clips is None or self._clip_ranges is None:
                self.clips, self._clip_uids = self._read_clips(items, ranges, links)
                self._clip_ranges = ranges
                return
            if ranges == self._clip_ranges:
                self._refresh_links(links)
                return
            # 检测到变化：只记区间（不读 uid），等锚定轨稳定 SETTLE_TIME 再分类（防拖动/多选中间态误判）
            self.pending = ranges
            self.pending_since = now
            self.pending_first = now
            self.last_active = now
            self.active_until = now + ACTIVE_WINDOW
            return
        if ranges != self.pending:
            # 还在变（拖动中/多步更新）：重置稳定计时（pending_first 保持，用于判断拖动时长）
            self.pending = ranges
            self.pending_since = now
            self.last_active = now
            self.active_until = now + ACTIVE_WINDOW
            return
        if now - self.pending_since < SETTLE_TIME:
            return
        # 已稳定：结算时读一次 uid 分类（防同区间换 uid 漏判）
        cur2, uids2 = self._read_clips(items, ranges, links)
        prev = self.clips
        old_ranges = self._clip_ranges
        old_uids = self._clip_uids
        if not cur2 and prev:
            # 锚定轨「突然全空」：视为读取抖动/轨道暂不可见，保守跳过（否则会按区间删光字幕）。
            # 基线更新为空，避免下一拍反复进入 pending 刷日志。
            self.log('subsync: anchor track read empty while baseline had %d clip(s) -> '
                     'treat as transient, skip (no subtitle deleted)' % len(prev))
            self.clips = {}
            self._clip_uids = ()
            self._clip_ranges = ()
            self.pending = None
            return
        self.clips = cur2
        self._clip_uids = uids2
        self._clip_ranges = ranges
        self.pending = None
        self.last_active = now
        added = [u for u in cur2 if u not in prev]
        removed = [u for u in prev if u not in cur2]
        moved = []      # (old_s, old_e, delta, uid)
        trimmed = []    # (old_s, old_e, new_s, new_e)
        for u in cur2:
            if u not in prev:
                continue
            os_, oe = prev[u][0], prev[u][1]
            ns, ne = cur2[u][0], cur2[u][1]
            if (ns, ne) == (os_, oe):
                continue
            if (ne - ns) == (oe - os_):
                moved.append((os_, oe, ns - os_, u))
            else:
                trimmed.append((os_, oe, ns, ne))

        # 1) 有片段消失
        if removed:
            if moved or added:
                # 波纹删除 / 分割 / 替换 / 插入：原生或新片段已接管，保守跳过
                self.log('subsync: clips removed %s + moved=%d added=%d -> ripple/split/replace, skip'
                         % ([(prev[u][0], prev[u][1]) for u in removed], len(moved), len(added)))
                return
            # v1.0.5：只有与目标字幕轨原生链接的片段，普通删除才同步删字幕
            linked_removed = [u for u in removed if len(prev[u]) >= 3 and prev[u][2]]
            if not linked_removed:
                self.log('subsync: plain delete clip(s) %s but not linked to subtitle -> skip '
                         '(link clip with subtitle first)'
                         % ([(prev[u][0], prev[u][1]) for u in removed],))
                return
            if len(linked_removed) < len(removed):
                self.log('subsync: plain delete: %d unlinked clip(s) skipped, only linked ones sync'
                         % (len(removed) - len(linked_removed)))
            rngs = merge_ranges([prev[u][:2] for u in linked_removed])
            self.log('subsync: plain delete linked clip(s) %s -> sync subtitles' % (rngs,))
            self._sleep(0.05)
            self.apply_sync(rngs, sub_t)
            return

        # 2) 只有平移（拖动 / 方向键微移）
        if moved and not trimmed and not added:
            if self._subs_selected(tl):
                # 字幕条目也在选中态：Resolve 原生会把它们一起搬走，daemon 不再动
                self.log('subsync: clip(s) moved %s but subtitle item(s) are selected '
                         '-> native move handles them, skip'
                         % ([(a, b, d) for (a, b, d, _u) in moved],))
                return
            ok = self._shift_subs(tl, sub_t, moved)
            if not ok:
                # 回滚到操作前基线（含区间、uid 与链接标记），下一拍会重新检测到差异并重试
                self.clips = prev
                self._clip_ranges = old_ranges
                self._clip_uids = old_uids
                self.active_until = time.time() + ACTIVE_WINDOW
            return

        # 3) 裁剪（只改一端或两端）
        if trimmed and not moved and not added:
            regs = []
            for (os_, oe, ns, ne) in trimmed:
                if ns > os_:
                    regs.append((os_, ns))
                if ne < oe:
                    regs.append((ne, oe))
            regs = merge_ranges(regs)
            if not regs:
                return   # 变长（向外扩展）：不处理
            self.log('subsync: clip(s) trimmed, removed region(s) %s -> sync subtitles' % (regs,))
            self._sleep(0.05)
            self.apply_sync(regs, sub_t)
            return

        # 4) 其它组合（平移+裁剪、新增/插入等）：保守跳过
        self.log('subsync: unclassified clip change (added=%d removed=%d moved=%d trimmed=%d) -> skip'
                 % (len(added), len(removed), len(moved), len(trimmed)))

    @staticmethod
    def _is_sub_item(it):
        try:
            ti = it.GetTrackTypeAndIndex()
            return bool(ti and str(ti[0]).lower() == 'subtitle')
        except Exception:
            return False

    def _subs_selected(self, tl):
        """当前选中项里是否含字幕条目（有则说明用户整体选了字幕，原生会一起移动）。
        先看选中列表两端各最多 8 项（全选时字幕条目成片在一端，1~3 次调用即命中），
        两端没命中且列表较小（<=16）直接判否；列表较大才全量扫描（很少走到）。"""
        try:
            sel = tl.GetSelectedClips() or []
        except Exception:
            return False
        n = len(sel)
        if n == 0:
            return False
        seen = set()
        for k in range(min(8, n)):
            for i in (k, n - 1 - k):
                if i in seen or i < 0 or i >= n:
                    continue
                seen.add(i)
                if self._is_sub_item(sel[i]):
                    return True
        if n <= 16:
            return False
        for i in range(n):
            if i in seen:
                continue
            if self._is_sub_item(sel[i]):
                return True
        return False

    def _sub_linked_to_uids(self, sub_it, uids):
        """字幕条目是否与给定 uid 集合中的任一片段原生链接。"""
        try:
            for x in (sub_it.GetLinkedItems() or []):
                try:
                    if x.GetUniqueId() in uids:
                        return True
                except Exception:
                    pass
        except Exception:
            pass
        return False

    def _shift_subs(self, tl, sub_t, moved):
        """把落在平移片段旧区间内、且未被原生链接带走的字幕条目整体平移相同 delta（按 delta 分组）。
        v1.0.5 修复（2026-12-31 09:32 实机循环 bug：整体拖动链接片段后内容不停往后移动）：
          · MoveItems 必须传 moveLinkedItems=False：否则 Resolve 会把与字幕原生链接的
            视频/音频片段一起搬走，守护下一拍又看到片段移动 → 再搬字幕 → 无限循环；
          · 已经由原生链接随片段一起移动的字幕（字幕 GetLinkedItems 命中本次移动片段 uid）
            跳过，避免二次平移。
        moved: [(old_s, old_e, delta, uid)]"""
        try:
            subs = tl.GetItemListInTrack('subtitle', sub_t) or []
        except Exception as e:
            self._err('read subs: %s' % e)
            return False
        sinfo = []
        for s in subs:
            try:
                sinfo.append((int(s.GetStart()), s))   # 只读 GetStart（574 条约 255ms）
            except Exception:
                pass
        moved_uids = set((m[3] for m in moved if len(m) > 3 and m[3]))
        groups = {}   # delta -> [(start, item)...]
        native_skipped = 0
        for m in moved:
            os_, oe, delta = m[0], m[1], m[2]
            if delta == 0:
                continue
            for (st, it) in sinfo:
                if os_ <= st < oe:
                    if moved_uids and self._sub_linked_to_uids(it, moved_uids):
                        native_skipped += 1
                        continue
                    groups.setdefault(delta, []).append((st, it))
        if native_skipped:
            self.log('subsync: %d subtitle item(s) already moved by native link -> skip shifting them'
                     % native_skipped)
        if not groups:
            self.log('subsync: clip(s) moved %s but no unlinked subtitle item inside old range, nothing to shift'
                     % ([(m[0], m[1], m[2]) for m in moved],))
            return True
        ok_all = True
        for delta, lst in groups.items():
            lst.sort(key=lambda x: x[0])
            target = lst[0][0] + delta
            try:
                # moveLinkedItems=False：字幕与片段原生链接时，绝不能牵动视频/音频片段
                r = tl.MoveItems([it for (_s, it) in lst], {'startFrame': target}, False)
            except Exception as e:
                r = 'ERR %s' % e
            self.log('subsync: clip(s) moved delta=%+d -> MoveItems(%d subtitle item(s), startFrame=%d, linked=False) -> %s'
                     % (delta, len(lst), target, r))
            if r is not True:
                ok_all = False
        return ok_all

    # ---------------- 未绑定模式：v0.1.4 旧行为（只处理普通删除） ----------------
    def poll_legacy(self, tl):
        now = time.time()
        ranges, sigs, cur, items, links = self._snapshot(tl)
        if ranges:
            self.sel = (now, ranges, sigs, items, links)
        if self.vid is None:
            self.vid = cur
            return
        if cur == self.vid:
            return
        old = self.vid
        self.vid = cur
        if now - self.last_handled < POLL_GUARD:
            return
        if not self.sel or now - self.sel[0] > SEL_FRESH:
            return
        if ranges:
            return
        old_items = list(old[1])
        new_items = list(cur[1])
        new_set = set(new_items)
        removed = []
        for (tr, s, e) in old_items:
            if (tr, s, e) not in new_set:
                removed.append((s, e))
        if not removed:
            return
        # v1.0.5：只对「选中且与字幕原生链接」的片段做删除同步；字幕条目本身不参与
        sel_items = self.sel[3] if len(self.sel) > 3 else ()
        sel_links = self.sel[4] if len(self.sel) > 4 else ()
        matched = []
        unlinked = []
        for idx, (a, b) in enumerate(sel_items):
            lk = sel_links[idx] if idx < len(sel_links) else False
            if lk is None:
                continue   # 选中的字幕条目，不是片段
            for (rs, re_) in removed:
                if abs(rs - a) <= 1 and abs(re_ - b) <= 1:
                    (matched if lk else unlinked).append((a, b))
                    break
        if unlinked:
            self.log('subsync: poll: plain delete: %d clip(s) not linked to subtitle -> skip %s'
                     % (len(unlinked), unlinked))
        if not matched:
            return
        old_set = set(old_items)
        moved = any(it not in old_set for it in new_items)
        if moved:
            self.log('subsync: poll: video track rippled/edited, removed clip(s) %s -> native handles subtitles, skip'
                     % (matched,))
            return
        self.log('subsync: poll: plain delete detected, removed clip(s) %s -> sync subtitles' % (matched,))
        self._sleep(0.05)
        self.last_handled = time.time()
        self.apply_sync(matched, None)
        self.last_handled = time.time()

    # ---------------- 事件触发（仅未绑定模式；绑定模式由轮询 diff 统一处理） ----------------
    def on_event(self, ev):
        if self.bind is not None:
            return   # 绑定模式：平移/裁剪/删除统一由 poll_bound 处理，事件不重复触发
        now = time.time()
        if ev.get('name') == 'trim':
            self.on_trim_event(ev, now)
            return
        if ev.get('name') != 'delete':
            return
        kind = ev.get('kind')
        if kind == 'ripple':
            self.log('subsync: hook event kind=ripple -> native already synced subtitles, skip')
            self.last_handled = now
            return
        if kind != 'plain':
            return
        if now - self.last_handled < HOOK_GUARD:
            return
        tl = self._tl()
        if tl is None:
            self.log('subsync: hook event kind=plain dropped: Resolve scripting unavailable (%s)'
                     % (LAST_REASON or 'unknown'))
            return
        key = self._tl_key(tl)
        if key != self.tl_key:
            self.tl_key = key
            self.sel = None
            self.vid = None
            self.log('subsync: hook event kind=plain on a different timeline, ignore')
            return
        if not self.sel or now - self.sel[0] > SEL_FRESH:
            self.log('subsync: hook event kind=plain but no fresh selection snapshot, ignore')
            return
        # v1.0.5：只对「选中且与字幕原生链接」的片段区间同步删字幕
        sel_items = self.sel[3] if len(self.sel) > 3 else ()
        sel_links = self.sel[4] if len(self.sel) > 4 else ()
        linked_pairs = [(a, b) for (a, b), lk in zip(sel_items, sel_links) if lk is True]
        unlinked_n = sum(1 for lk in sel_links if lk is False)
        if not linked_pairs:
            self.log('subsync: hook event kind=plain but selected clip(s) not linked to subtitle -> skip')
            return
        if unlinked_n:
            self.log('subsync: hook event kind=plain: %d selected clip(s) not linked to subtitle skipped' % unlinked_n)
        ranges = merge_ranges(linked_pairs)
        if self.video_covers(tl, ranges):
            self.log('subsync: hook event kind=plain ranges=%s but video track still covers them -> split/not a delete, skip'
                     % (ranges,))
            self.last_handled = now
            return
        self.log('subsync: hook event kind=plain ranges=%s (linked) -> sync' % (ranges,))
        self.last_handled = now
        self._sleep(0.12)
        self.apply_sync(ranges, None)
        self.last_handled = time.time()

    def on_trim_event(self, ev, now):
        kind = ev.get('kind') or '?'
        tl = self._tl()
        if tl is None:
            self.log('subsync: hook event kind=trim-%s dropped: Resolve scripting unavailable (%s)'
                     % (kind, LAST_REASON or 'unknown'))
            return
        key = self._tl_key(tl)
        if key != self.tl_key:
            self.tl_key = key
            self.sel = None
            self.vid = None
            self.log('subsync: hook event kind=trim-%s on a different timeline, ignore' % kind)
            return
        prev = self.sel
        if not prev or len(prev) < 4 or not prev[3]:
            self.log('subsync: hook event kind=trim-%s but no selection snapshot, ignore' % kind)
            return
        prev_items, prev_sigs = prev[3], prev[2]
        self.log('subsync: hook event kind=trim-%s -> wait for clip range change' % kind)
        t0 = time.time()
        while time.time() - t0 < 0.8 and not self._stopping():
            try:
                ranges, sigs, cur, items, _links = self._snapshot(tl)
            except Exception as e:
                self.log('ERR subsync trim snapshot: %s' % e)
                break
            regs = self.trim_regions(prev_items, prev_sigs, items, sigs)
            if regs:
                self.log('subsync: hook event kind=trim-%s trimmed-away region(s) %s -> sync subtitles'
                         % (kind, regs))
                self._sleep(0.05)
                self.last_handled = time.time()
                self.apply_sync(regs, None)
                self.last_handled = time.time()
                self.log('subsync: trim-%s done in %.0f ms' % (kind, (time.time() - t0) * 1000))
                return
            self._sleep(0.03)
        self.log('subsync: hook event kind=trim-%s but no clip range change detected (nothing trimmed)' % kind)

    # ---------------- 字幕同步（删/裁区间内字幕，不移动其它字幕） ----------------
    def apply_sync(self, ranges, sub_track=None):
        ranges = merge_ranges(ranges or [])
        if not ranges:
            return
        tl = self._tl()
        if tl is None:
            self.log('ERR subsync apply_sync: timeline not available')
            return
        if sub_track:
            track_list = [sub_track]
        else:
            track_list = list(range(1, (tl.GetTrackCount('subtitle') or 0) + 1))
        max_b = max(b for (_a, b) in ranges)
        subs = []
        scanned = 0
        for t in track_list:
            try:
                items = tl.GetItemListInTrack('subtitle', t) or []
            except Exception:
                items = []
            for it in items:
                scanned += 1
                try:
                    s = int(it.GetStart())
                except Exception:
                    continue
                if s >= max_b:
                    continue   # 起点已在所有区间终点之后，不可能相交 → 不读 GetEnd
                try:
                    e = int(it.GetEnd())
                except Exception:
                    continue
                subs.append([it, t, s, e])
        if not subs:
            self.log('subsync: apply_sync: no subtitle items intersect ranges (scanned=%d)' % scanned)
            return
        delete_items = []
        trims = []
        for sub in subs:
            it, t, s, e = sub
            hit = None
            for (a, b) in ranges:
                if s < b and e > a:
                    hit = (a, b)
                    break
            if hit is None:
                continue
            a, b = hit
            if s >= a and e <= b:
                delete_items.append(it)
            elif s < a:
                # 左段相交，或横跨整个区间：保留左段（结束帧裁到 a）
                trims.append((it, 'end', a))
            else:
                # 右段相交：起始帧裁到 b，保留右段
                trims.append((it, 'start', b))
        self.log('subsync: apply_sync: ranges=%s | scanned=%d candidates=%d delete=%d trim=%d'
                 % (ranges, scanned, len(subs), len(delete_items), len(trims)))
        # 1) 裁剪
        for (it, act, val) in trims:
            try:
                ok = it.SetEnd(val, False, False) if act == 'end' else it.SetStart(val, False, False)
            except Exception as e:
                ok = 'ERR %s' % e
            self.log('subsync:   trim %s -> %d : %s' % (act, val, ok))
        # 2) 整条删除
        if delete_items:
            try:
                ok = tl.DeleteClips(delete_items, False)
            except Exception as e:
                ok = 'ERR %s' % e
            self.log('subsync:   DeleteClips(%d) -> %s' % (len(delete_items), ok))


class Runner(threading.Thread):
    """daemon 里的字幕联动线程：增量读事件文件 + 每 0.12s tick 一次。"""

    def __init__(self, log=None, get_cfg=None, events_file=None):
        threading.Thread.__init__(self, name='subsync', daemon=True)
        self._log = log or _default_log
        self._get_cfg = get_cfg or (lambda: {})
        self._evf = events_file
        self._stop_ev = threading.Event()
        self.ss = SubSync(log=self._log)
        self.ss.stop_ev = self._stop_ev
        self._ev_off = 0
        self._last_err = 0.0

    def stop(self):
        self._stop_ev.set()

    def _drain_events(self, cfg):
        if not self._evf:
            return
        try:
            sz = os.path.getsize(self._evf)
        except OSError:
            return
        if sz < self._ev_off:
            self._ev_off = 0
        if sz == self._ev_off:
            return
        try:
            with open(self._evf, 'rb') as f:
                f.seek(self._ev_off)
                chunk = f.read()
        except OSError:
            return
        if not chunk:
            return
        # 只消费到最后一个换行：agent 正在 append 时可能读到半行，半行留到下一拍再读，
        # 否则这行事件会被 json 解析失败后永久丢弃。
        end = chunk.rfind(b'\n')
        if end < 0:
            if len(chunk) > 4 * 1024 * 1024:   # 异常超长单行：丢弃，避免永久卡住偏移
                self._ev_off += len(chunk)
            return
        self._ev_off += end + 1
        data = chunk[:end + 1].decode('utf-8', errors='replace')
        now_ms = time.time() * 1000
        for line in data.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            if not isinstance(ev, dict):
                continue
            ts = ev.get('ts') or 0
            try:
                ts = float(ts)
            except Exception:
                ts = 0
            if ts and now_ms - ts > EVENT_STALE_MS:
                continue   # 守护没运行期间积压的旧事件
            try:
                self.ss.on_event(ev)
            except Exception as e:
                self._err('on_event: %s: %s' % (type(e).__name__, e))

    def _err(self, msg):
        now = time.time()
        if now - self._last_err > 5:
            self._last_err = now
            self._log('ERR subsync %s' % msg)

    def run(self):
        self._log('subsync: thread v%s started' % VERSION)
        try:
            self._ev_off = os.path.getsize(self._evf) if self._evf else 0
        except OSError:
            self._ev_off = 0
        cfg = {}
        cfg_t = 0.0
        while not self._stop_ev.is_set():
            now = time.time()
            if now - cfg_t > 0.5:
                cfg_t = now
                try:
                    cfg = self._get_cfg() or {}
                except Exception:
                    cfg = {}
            try:
                enabled = bool(cfg.get('subsync', True))
                if enabled:
                    self._drain_events(cfg)
                self.ss.tick(cfg, enabled=enabled)
            except Exception as e:
                self._err('loop: %s: %s' % (type(e).__name__, e))
            self._stop_ev.wait(self.ss.next_wait())
        self._log('subsync: thread exiting')


if __name__ == '__main__':
    # 单独运行（排障用）：python subsync.py —— 只轮询，不读事件文件
    r = Runner(log=_default_log, get_cfg=lambda: {'subsync': True, 'subsync_track': os.environ.get('SUBSYNC_TRACK', '')})
    r.daemon = False
    try:
        r.run()
    except KeyboardInterrupt:
        pass
