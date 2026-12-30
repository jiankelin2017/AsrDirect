# -*- coding: utf-8 -*-
"""离线 mock 测试 subsync v1.0.6：防抖/选中短路/防误删 + 空闲退避 + 每拍调用精简
+ 删除同步需原生链接前提 + 链接整体拖动无循环（MoveItems linked=False）。
注意：必须 monkeypatch SS.connect，避免 apply_sync 的 _tl() 连到真实 Resolve。"""
import os, sys, time
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'core'))
import subsync as SS

class FakeItem:
    def __init__(self, uid, s, e, track=('audio', 1), cnt=None, links=None):
        self.uid, self.s, self.e, self.track = uid, s, e, track
        self.cnt = cnt if cnt is not None else {}
        self.links = list(links or [])
    def GetUniqueId(self):
        self.cnt['uid'] = self.cnt.get('uid', 0) + 1
        return self.uid
    def GetStart(self): return self.s
    def GetEnd(self): return self.e
    def GetDuration(self): return self.e - self.s
    def GetName(self): return self.uid
    def GetTrackTypeAndIndex(self): return list(self.track)
    def GetLinkedItems(self): return list(self.links)
    def SetStart(self, v, *a): self.s = v; return True
    def SetEnd(self, v, *a): self.e = v; return True

class FakeTL:
    def __init__(self):
        self.cnt = {}
        self.clips = [FakeItem('a', 0, 100, cnt=self.cnt), FakeItem('b', 100, 200, cnt=self.cnt)]
        self.subs = [FakeItem('s1', 10, 20, ('subtitle', 1)), FakeItem('s2', 50, 60, ('subtitle', 1)),
                     FakeItem('s3', 110, 120, ('subtitle', 1)), FakeItem('s4', 180, 190, ('subtitle', 1))]
        self.selected = []
        self.calls = []
    def GetUniqueId(self): return 'tl-mock'
    def GetName(self): return 'mock'
    def GetEndFrame(self): return 0
    def GetTrackCount(self, k): return 1
    def GetItemListInTrack(self, k, i): return self.clips if k == 'audio' else self.subs
    def GetSelectedClips(self): return self.selected
    def MoveItems(self, items, pos, *a):
        self.calls.append(('MoveItems', len(items), pos, a[0] if a else True))
        cur = min(it.s for it in items)
        d = pos['startFrame'] - cur
        for it in items: it.s += d; it.e += d
        return True
    def DeleteClips(self, items, *a):
        self.calls.append(('DeleteClips', len(items)))
        for it in items:
            if it in self.subs: self.subs.remove(it)
        return True

CUR = {'tl': None}
SS.connect = lambda log=None: CUR['tl']   # 关键：mock 掉真实 Resolve 连接

def mk(linked=False):
    tl = FakeTL()
    if linked:
        for it in tl.clips:
            it.links = [FakeItem('lk-' + it.uid, it.s, it.e, ('subtitle', 1))]
    ss = SS.SubSync(log=lambda m: print('   log:', m))
    ss.tl_key = 'tl-mock'
    ss.bind = (1, 'audio', 1)
    ss.clips = {it.uid: (it.s, it.e, bool(it.links)) for it in tl.clips}
    ss._clip_uids = tuple(it.uid for it in tl.clips)
    ss._clip_ranges = tuple((it.s, it.e) for it in tl.clips)
    ss.last_active = time.time()
    CUR['tl'] = tl
    return tl, ss

def pump(tl, ss, n=8, dt=0.06):
    for _ in range(n):
        ss.poll_bound(tl, ss.bind)
        time.sleep(dt)

print('T1 单片段平移（未选字幕）→ 稳定后 MoveItems 搬 2 条字幕')
tl, ss = mk()
tl.clips[1].s, tl.clips[1].e = 130, 230
pump(tl, ss)
print('   calls=', tl.calls, '| subs=', [(s.s, s.e) for s in tl.subs])
assert tl.calls and tl.calls[0][0] == 'MoveItems' and tl.calls[0][1] == 2 and tl.calls[0][2]['startFrame'] == 140

print('T2 平移 + 字幕处于选中态 → 不调用 MoveItems（原生搬）')
tl, ss = mk()
tl.selected = tl.subs[:]
tl.clips[1].s, tl.clips[1].e = 130, 230
pump(tl, ss)
print('   calls=', tl.calls)
assert tl.calls == []

print('T3 拖动中间态（moved→trim→removed+added 混合）→ 只按最终稳定态跳过，0 删除')
tl, ss = mk()
tl.clips[1].s, tl.clips[1].e = 130, 230
ss.poll_bound(tl, ss.bind)
tl.clips[1].s, tl.clips[1].e = 130, 200
ss.poll_bound(tl, ss.bind)
tl.clips = tl.clips[:1] + [FakeItem('c', 130, 200)]
pump(tl, ss, n=10, dt=0.06)
print('   calls=', tl.calls, '| subs=', len(tl.subs))
assert tl.calls == [] and len(tl.subs) == 4

print('T4 稳定 trim → 裁/删被裁区间字幕')
tl, ss = mk()
tl.clips[1].s, tl.clips[1].e = 130, 200   # 头部裁掉 [100,130)：s3(110,120) 整条删
pump(tl, ss)
print('   calls=', tl.calls, '| subs=', [(s.uid, s.s, s.e) for s in tl.subs])
assert ('DeleteClips', 1) in tl.calls and all(s.uid != 's3' for s in tl.subs)

print('T5 稳定普通删除 → 删区间内字幕（需片段已与字幕原生链接）')
tl, ss = mk()
tl.clips[1].links = [FakeItem('lk-b', 100, 200, ('subtitle', 1))]
pump(tl, ss, n=2, dt=0.02)          # 区间不变，刷新链接标记
tl.clips = [tl.clips[0]]
pump(tl, ss)
print('   calls=', tl.calls, '| subs=', [(s.uid, s.s, s.e) for s in tl.subs])
assert ('DeleteClips', 2) in tl.calls and len(tl.subs) == 2

print('T6 退避时序：pending 0.2（拖动>0.6s 0.35）→ active 0.12 → 空闲 0.35/0.6/1.0')
tl, ss = mk()
ss.active_until = 0.0
ss.last_active = time.time() - 1.0
assert ss.next_wait() == SS.IDLE_INTERVAL, ss.next_wait()
ss.last_active = time.time() - 5.0
assert ss.next_wait() == SS.IDLE_INTERVAL_MID, ss.next_wait()
ss.last_active = time.time() - 20.0
assert ss.next_wait() == SS.IDLE_INTERVAL_MAX, ss.next_wait()
ss.last_active = time.time()
ss.active_until = time.time() + 1.0
assert ss.next_wait() == SS.POLL_INTERVAL
ss.active_until = 0.0
ss.pending = ((0, 100), (100, 200))
ss.pending_first = time.time()
assert ss.next_wait() == SS.PENDING_INTERVAL, ss.next_wait()
ss.pending_first = time.time() - 1.0
assert ss.next_wait() == SS.PENDING_INTERVAL_SLOW, ss.next_wait()
print('   ok: 0.12 / 0.2 / 0.35 / 0.35 / 0.6 / 1.0')

print('T7 空闲每拍不读 GetUniqueId（区间没变直接返回）')
tl, ss = mk()
tl.cnt.clear()
for _ in range(5):
    ss.poll_bound(tl, ss.bind)
print('   uid calls =', tl.cnt.get('uid', 0))
assert tl.cnt.get('uid', 0) == 0

print('T8 pending 期间不读 GetUniqueId，结算时才读一次')
tl, ss = mk()
tl.cnt.clear()
tl.clips[1].s, tl.clips[1].e = 130, 230
ss.poll_bound(tl, ss.bind)        # 首次检测到变化 → pending
assert ss.pending is not None and tl.cnt.get('uid', 0) == 0
tl.clips[1].s, tl.clips[1].e = 130, 240   # 还在变
ss.poll_bound(tl, ss.bind)
assert tl.cnt.get('uid', 0) == 0
tl.clips[1].s, tl.clips[1].e = 130, 230   # 变回 moved +30
ss.poll_bound(tl, ss.bind)
assert tl.cnt.get('uid', 0) == 0
time.sleep(0.35)
ss.poll_bound(tl, ss.bind)        # 结算
print('   uid calls at settle =', tl.cnt.get('uid', 0), '| calls=', tl.calls)
assert tl.cnt.get('uid', 0) > 0 and tl.calls and tl.calls[0][0] == 'MoveItems'

print('T9 _subs_selected 两端抽样（500+ 选中，字幕在末端只查 2 次）')
class CountItem(FakeItem):
    def GetTrackTypeAndIndex(self):
        self.cnt['tti'] = self.cnt.get('tti', 0) + 1
        return list(self.track)
tl, ss = mk()
cnt = {}
tl.selected = [CountItem('v%d' % i, i, i + 1, ('video', 1), cnt) for i in range(5)] + \
              [CountItem('s%d' % i, i, i + 1, ('subtitle', 1), cnt) for i in range(500)]
assert ss._subs_selected(tl) is True
print('   tti calls =', cnt.get('tti', 0))
assert cnt.get('tti', 0) <= 3
cnt2 = {}
tl.selected = [CountItem('v%d' % i, i, i + 1, ('video', 1), cnt2) for i in range(5)]
assert ss._subs_selected(tl) is False
print('   no-sub tti calls =', cnt2.get('tti', 0))
assert cnt2.get('tti', 0) == 5

print('T10 parse_binding / 非法绑定门禁')
assert SS.parse_binding('ST1=A1') == (1, 'audio', 1)
assert SS.parse_binding(' st2 = v3 ') == (2, 'video', 3)
assert SS.parse_binding('') is None and SS.parse_binding('off') is None
assert SS.parse_binding('ST0=A1') is None and SS.parse_binding('ST1=X1') is None
assert SS.parse_binding('ST100=A1') is None and SS.parse_binding('ST1=A100') is None
assert SS.valid_binding_str('off') and SS.valid_binding_str('') and SS.valid_binding_str('ST99=V99')
assert not SS.valid_binding_str('ST1=A1; rm -rf') and not SS.valid_binding_str('ST1=A0')
print('   ok: 合法/越界/注入形态全部按预期')

print('T11 锚定轨读取为空但基线非空 → 保守跳过，不删字幕')
tl, ss = mk()
ss.clips = {it.uid: (it.s, it.e) for it in tl.clips}
ss._clip_ranges = tuple((it.s, it.e) for it in tl.clips)
orig_list = tl.clips
tl.clips = []
pump(tl, ss, n=8, dt=0.06)
print('   calls=', tl.calls, '| subs=', len(tl.subs), '| clips baseline=', ss.clips)
assert tl.calls == [] and len(tl.subs) == 4 and ss.clips == {}
tl.clips = orig_list
pump(tl, ss, n=8, dt=0.06)
print('   after clips return: calls=', tl.calls, '| subs=', len(tl.subs))
assert tl.calls == [] and len(tl.subs) == 4   # 片段重新出现按新增处理，保守跳过

print('T12 GetItemListInTrack 返回 None / 区间读取异常 → 跳过本拍')
tl, ss = mk()
ss.clips = {it.uid: (it.s, it.e) for it in tl.clips}
ss._clip_ranges = tuple((it.s, it.e) for it in tl.clips)
orig_fn = tl.GetItemListInTrack
tl.GetItemListInTrack = lambda k, i: None
for _ in range(5):
    ss.poll_bound(tl, ss.bind)
assert tl.calls == [] and len(tl.subs) == 4 and ss.pending is None
tl.GetItemListInTrack = orig_fn
class BadItem(FakeItem):
    def GetStart(self): raise RuntimeError('boom')
tl.clips = [FakeItem('a', 0, 100), BadItem('b', 100, 200)]
for _ in range(5):
    ss.poll_bound(tl, ss.bind)
assert tl.calls == [] and len(tl.subs) == 4
print('   ok: None / 异常均未触发删改')

print('T13 apply_sync([]) 空区间不抛异常')
tl, ss = mk()
ss.apply_sync([])
ss.apply_sync([(5, 5)])
assert tl.calls == []
print('   ok')

print('T14 MoveItems 失败 → 回滚基线并在下一拍重试')
tl, ss = mk()
ss.clips = {it.uid: (it.s, it.e) for it in tl.clips}
ss._clip_ranges = tuple((it.s, it.e) for it in tl.clips)
orig_move = tl.MoveItems
fail = {'n': 2}
def flaky_move(items, pos, *a):
    if fail['n'] > 0:
        fail['n'] -= 1
        return False
    return orig_move(items, pos, *a)
# poll_bound 每拍最多处理一次（处理完回滚，下一拍重新检测到变化 → pending 0.3s → 再试）
tl.MoveItems = flaky_move
tl.clips[1].s, tl.clips[1].e = 130, 230
for _ in range(40):
    ss.poll_bound(tl, ss.bind)
    time.sleep(0.06)
print('   calls=', tl.calls, '| subs=', [(s.s, s.e) for s in tl.subs])
assert tl.calls and tl.calls[-1][0] == 'MoveItems' and tl.calls[-1][2]['startFrame'] == 140
assert (140, 150) in [(s.s, s.e) for s in tl.subs]

print('T15 事件文件半行：只消费到最后一个换行，半行留到下一拍')
import os, tempfile, json
class _EvSink:
    def __init__(self):
        self.evs = []
    def on_event(self, ev):
        self.evs.append(ev)
r = SS.Runner(log=lambda m: None, get_cfg=lambda: {}, events_file=None)
sink = _EvSink()
r.ss = sink
fd, path = tempfile.mkstemp(suffix='.jsonl')
os.close(fd)
r._evf = path
now_ms = int(time.time() * 1000)
ev1 = json.dumps({'t': 'event', 'name': 'delete', 'kind': 'plain', 'ts': now_ms})
ev2 = json.dumps({'t': 'event', 'name': 'delete', 'kind': 'plain', 'ts': now_ms})
with open(path, 'wb') as f:
    f.write((ev1 + '\n' + ev2[:10]).encode('utf-8'))
r._drain_events({})
assert len(sink.evs) == 1 and r._ev_off == len(ev1) + 1, (len(sink.evs), r._ev_off)
with open(path, 'ab') as f:
    f.write((ev2[10:] + '\n').encode('utf-8'))
r._drain_events({})
print('   events=', len(sink.evs), 'offset=', r._ev_off)
assert len(sink.evs) == 2
os.remove(path)

print('T16 绑定模式普通删除需原生链接：未链接跳过；链接后无需改区间也能刷新并同步')
tl, ss = mk(linked=False)
tl.clips = [tl.clips[0]]
pump(tl, ss)
print('   unlinked: calls=', tl.calls, '| subs=', len(tl.subs))
assert tl.calls == [] and len(tl.subs) == 4

tl, ss = mk(linked=False)
tl.clips[1].links = [FakeItem('lk-b', 100, 200, ('subtitle', 1))]
pump(tl, ss, n=2, dt=0.02)          # 区间不变，仅刷新链接标记
tl.clips = [tl.clips[0]]
pump(tl, ss)
print('   linked-after-refresh: calls=', tl.calls, '| subs=', [(s.uid) for s in tl.subs])
assert ('DeleteClips', 2) in tl.calls and len(tl.subs) == 2

tl, ss = mk(linked=False)
tl.clips.append(FakeItem('c', 200, 300, cnt=tl.cnt))
ss.clips['c'] = (200, 300, False)
ss._clip_uids = ('a', 'b', 'c')
ss._clip_ranges = ((0, 100), (100, 200), (200, 300))
tl.clips[0].links = [FakeItem('lk-a', 0, 100, ('subtitle', 1))]
pump(tl, ss, n=2, dt=0.02)
tl.clips = [tl.clips[1]]             # 删 a(已链接)+c(未链接)，只删 a 区间字幕
pump(tl, ss)
print('   mixed: calls=', tl.calls, '| subs=', [(s.uid) for s in tl.subs])
assert ('DeleteClips', 2) in tl.calls and sorted(s.uid for s in tl.subs) == ['s3', 's4']

print('T17 未绑定模式 hook 事件普通删除：未链接跳过，链接才同步')
ss = SS.SubSync(log=lambda m: print('   log:', m))
tl = FakeTL()
CUR['tl'] = tl
tl.GetItemListInTrack = lambda k, i: (tl.subs if k == 'subtitle' else [])
ss.tl_key = 'tl-mock'
ss.bind = None
ss.sel = (time.time(), [(0, 100)], [('a', 100)], ((0, 100),), (False,))
ss.last_handled = 0.0
ss.on_event({'name': 'delete', 'kind': 'plain'})
print('   unlinked: calls=', tl.calls, '| subs=', len(tl.subs))
assert tl.calls == [] and len(tl.subs) == 4
ss.last_handled = 0.0
ss.sel = (time.time(), [(0, 100)], [('a', 100)], ((0, 100),), (True,))
ss.on_event({'name': 'delete', 'kind': 'plain'})
print('   linked: calls=', tl.calls, '| subs=', [s.uid for s in tl.subs])
assert ('DeleteClips', 2) in tl.calls and sorted(s.uid for s in tl.subs) == ['s3', 's4']

print('T18 _snapshot 链接标记：片段按 GetLinkedItems 判定，字幕条目记 None')
ss = SS.SubSync(log=lambda m: None)
tl = FakeTL()
lk_sub = FakeItem('lk', 0, 0, ('subtitle', 1))
tl.selected = [FakeItem('v1', 0, 100, ('video', 1), links=[lk_sub]),
               FakeItem('v2', 100, 200, ('video', 1)),
               FakeItem('s1', 10, 20, ('subtitle', 1))]
ranges, sigs, cur, items, links = ss._snapshot(tl)
print('   links=', links)
assert links == (True, False, None)

print('T19 v1.0.5 循环修复：整体拖动已链接片段+字幕（原生带走字幕）→ 守护不再搬字幕、不循环')
tl, ss = mk(linked=False)
clip_b = tl.clips[1]
clip_b.links = [tl.subs[2]]                  # b 与 s3 原生链接
tl.subs[2].links = [clip_b]
pump(tl, ss, n=2, dt=0.02)                   # 刷新链接标记
clip_b.s += 105; clip_b.e += 105             # 模拟原生整体拖动：片段和链接字幕一起 +105
tl.subs[2].s += 105; tl.subs[2].e += 105
tl.subs[3].links = []                        # s4 未链接，仍在旧区间 [100,200) 内
pump(tl, ss, n=8, dt=0.06)
print('   calls=', tl.calls, '| subs=', [(s.uid, s.s, s.e) for s in tl.subs])
# 只应搬一次 s4（无链接的字幕），且 moveLinkedItems=False；链接字幕 s3 只 +105 一次
assert len(tl.calls) == 1 and tl.calls[0][0] == 'MoveItems' and tl.calls[0][1] == 1 and tl.calls[0][3] is False
assert (tl.subs[2].s, tl.subs[2].e) == (215, 225) and (tl.subs[3].s, tl.subs[3].e) == (285, 295)

print('T20 已链接片段整体移动且区间内没有未链接字幕 → 0 次 MoveItems')
tl, ss = mk(linked=False)
clip_b = tl.clips[1]
subs_b = [s for s in tl.subs if 100 <= s.s < 200]
clip_b.links = list(subs_b)
for s in subs_b: s.links = [clip_b]
pump(tl, ss, n=2, dt=0.02)
clip_b.s += 105; clip_b.e += 105
for s in subs_b: s.s += 105; s.e += 105
pump(tl, ss, n=8, dt=0.06)
print('   calls=', tl.calls, '| subs=', [(s.uid, s.s, s.e) for s in tl.subs])
assert tl.calls == []

print('ALL OK')
