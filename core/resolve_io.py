# -*- coding: utf-8 -*-
"""与 DaVinci Resolve 打交道的薄层（新项目独立实现，不 import 旧插件）。

只做三件事：
    resolve_running()  判断 Resolve.exe 是否在进程表里
    connect()          连上正在运行的 Resolve
    timeline_fps()     取时间线帧率
"""
import os
import sys

def _default_api():
    pd = os.environ.get("PROGRAMDATA") or r"C:\ProgramData"
    return os.path.join(pd, "Blackmagic Design", "DaVinci Resolve",
                        "Support", "Developer", "Scripting")


API = _default_api()


def _lib_candidates():
    """按本机环境动态列出 fusionscript.dll 候选位置（不写死用户目录）。"""
    out = []
    lib_env = (os.environ.get("RESOLVE_SCRIPT_LIB") or "").strip()
    if lib_env:
        out.append(lib_env)
    roots = []
    for env_name in ("ProgramFiles", "ProgramFiles(x86)"):
        v = (os.environ.get(env_name) or "").strip()
        if v:
            roots.append(v)
    local = (os.environ.get("LOCALAPPDATA") or "").strip()
    if local:
        roots.append(os.path.join(local, "Programs"))
    subs = (
        os.path.join("Blackmagic Design", "DaVinci Resolve"),
        os.path.join("Blackmagic Design", "DaVinci Resolve Studio"),
        os.path.join("Blackmagic Design", "DaVinci Resolve", "Fusion"),
        "DaVinci Resolve",
    )
    bases = list(roots) + ["D:" + os.sep, "C:" + os.sep]
    for base in bases:
        if base.rstrip("\\/").lower().endswith("davinci resolve") or base.rstrip("\\/").lower().endswith("fusion"):
            out.append(os.path.join(base, "fusionscript.dll"))
            continue
        for sub in subs:
            out.append(os.path.join(base, sub, "fusionscript.dll"))
    for d in ("D:", "C:"):
        for pf in ("Program Files", "Program Files (x86)"):
            out.append(os.path.join(d + os.sep, pf, "Blackmagic Design",
                                    "DaVinci Resolve", "fusionscript.dll"))
    seen, uniq = set(), []
    for p in out:
        k = os.path.normcase(os.path.abspath(p))
        if k not in seen:
            seen.add(k)
            uniq.append(p)
    return uniq


LIB_CANDIDATES = _lib_candidates()


LAST_ERROR = ""   # 上一次 connect() 失败的具体原因（给调用方写日志/状态用）


def _find_resolve_pid():
    """进程内枚举 Resolve.exe 的 PID（Toolhelp32 快照，不创建子进程）。

    返回 >0 找到的 PID；0 表示没在运行；None 表示枚举本身失败（调用方自行回退）。
    """
    try:
        import ctypes
        from ctypes import wintypes as wt
        k = ctypes.windll.kernel32
        k.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
        k.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
        k.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        k.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        k.CloseHandle.argtypes = [ctypes.c_void_p]

        class _PE32W(ctypes.Structure):
            _fields_ = [("dwSize", wt.DWORD), ("cntUsage", wt.DWORD),
                        ("th32ProcessID", wt.DWORD), ("th32DefaultHeapID", ctypes.c_void_p),
                        ("th32ModuleID", wt.DWORD), ("cntThreads", wt.DWORD),
                        ("th32ParentProcessID", wt.DWORD), ("pcPriClassBase", ctypes.c_long),
                        ("dwFlags", wt.DWORD), ("szExeFile", wt.WCHAR * 260)]

        snap = k.CreateToolhelp32Snapshot(0x2, 0)
        if not snap or snap == ctypes.c_void_p(-1).value:
            return None
        try:
            pe = _PE32W()
            pe.dwSize = ctypes.sizeof(_PE32W)
            if not k.Process32FirstW(snap, ctypes.byref(pe)):
                return None
            while True:
                if (pe.szExeFile or "").lower() == "resolve.exe":
                    return int(pe.th32ProcessID)
                if not k.Process32NextW(snap, ctypes.byref(pe)):
                    break
        finally:
            k.CloseHandle(snap)
        return 0
    except Exception:
        return None


def resolve_running():
    """Resolve.exe 是否在进程表里。只用来区分"没开软件"和"软件拒绝脚本"。

    ★ 优先走进程内 Toolhelp32 快照（微秒级、不建子进程）；旧实现每轮 spawn 一次
      tasklist，空闲 10 秒一轮也在反复创建进程。枚举失败才退回 tasklist。
    """
    pid = _find_resolve_pid()
    if pid is not None:
        return pid > 0
    try:
        import subprocess
        # 守护跑在 pythonw（无控制台）里，tasklist 是控制台程序：
        # 不隐藏会每轮检测都闪一下黑窗口。跟 asr_engine.py 的 ffmpeg 调用保持一致。
        si, flags = None, 0
        if os.name == "nt":
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 0          # SW_HIDE
            flags = 0x08000000          # CREATE_NO_WINDOW
        r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq Resolve.exe", "/NH"],
                           capture_output=True, timeout=10,
                           startupinfo=si, creationflags=flags)
    except Exception:
        return None            # 查不了就别下结论
    return b"Resolve.exe" in (r.stdout or b"")


def connect(log=print):
    """连上 Resolve。成功返回 app 对象；失败返回 None，并把原因写进 LAST_ERROR。

    失败分四档，原来一律记成"连不上"，排障时看不出是软件没开还是脚本被关：
      ① 脚本 API 目录 / fusionscript.dll 不在（安装位置不对或没装 Studio）
      ② 导入 DaVinciResolveScript 失败（API 与软件版本不匹配、位数不对）
      ③ scriptapp() 抛异常
      ④ scriptapp() 返回 None（Resolve 没运行，或外部脚本权限没开）
    """
    global LAST_ERROR
    LAST_ERROR = ""

    def fail(msg):
        global LAST_ERROR
        LAST_ERROR = msg
        log("连接 Resolve 失败：%s" % msg)
        return None

    # 优先尊重用户/安装器设置的环境变量，缺失或指向无效路径时才用探测值
    api_env = os.environ.get("RESOLVE_SCRIPT_API") or ""
    api = api_env if (api_env and os.path.isdir(api_env)) else API
    lib_env = os.environ.get("RESOLVE_SCRIPT_LIB") or ""
    lib = lib_env if (lib_env and os.path.exists(lib_env)) else next(
        (p for p in LIB_CANDIDATES if os.path.exists(p)), None)
    if not os.path.isdir(api):
        return fail("脚本 API 目录不存在：%s（Resolve 的「外部脚本」组件没装？）" % api)
    if not lib:
        return fail("找不到 fusionscript.dll（安装位置不在默认路径，"
                    "可用 RESOLVE_SCRIPT_LIB 指定）")
    if not (api_env and os.path.isdir(api_env)):
        os.environ["RESOLVE_SCRIPT_API"] = api
    if not (lib_env and os.path.exists(lib_env)):
        os.environ["RESOLVE_SCRIPT_LIB"] = lib
    mods = os.path.join(api, "Modules")
    if mods not in sys.path:
        sys.path.insert(0, mods)
    try:
        import DaVinciResolveScript as dvr
    except Exception as e:
        return fail("导入 DaVinciResolveScript 失败：%s: %s" % (type(e).__name__, e))
    try:
        rs = dvr.scriptapp("Resolve")
    except Exception as e:
        return fail("调用 scriptapp 抛异常：%s: %s" % (type(e).__name__, e))
    if rs is None:
        if resolve_running() is False:
            return fail("Resolve 没有运行")
        return fail("Resolve 在运行但拒绝了脚本连接（首选项 → 系统 → 常规 → "
                    "「外部脚本使用」要设为「本地」，改完必须重启 Resolve）")
    return rs


def timeline_fps(tl):
    """时间线帧率（兼容 '29.97 DF' 这类带后缀的设置值）。"""
    try:
        raw = str(tl.GetSetting("timelineFrameRate") or "").strip()
        f = float(raw.split()[0]) if raw else 30.0
        return f if 1 < f < 240 else 30.0
    except Exception:
        return 30.0
