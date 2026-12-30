# -*- coding: utf-8 -*-
"""AsrDirect 安装器（控制台版）

安装器本体很小（只带脚本），
**运行环境与模型在安装时按需下载**，不塞进安装包。

用法：
    python install.py                 # 装到 D:\\AsrDirect，模型缺失才下
    python install.py --base D:\\AsrDirect
    python install.py --skip-models   # 只铺程序，不下模型

它做六件事：
    1. 把程序文件铺到安装目录（core / run.cmd）
    2. 写 paths.json（模型、运行时、输出目录）
    3. 部署 Python 运行时（3.12.9 embeddable + pip + torch + 推理依赖）
    4. 下载两个模型（Qwen3-ASR-1.7B-hf + Qwen3-ForcedAligner-0.6B-hf）
    5. 装 Resolve 菜单面板（工作区 → 脚本 → AsrDirect）与「随 DaVinci 启停」监视器
    6. 汇总结果

打包成 exe 后（PyInstaller 单文件），payload 由 sys._MEIPASS 提供，
本文件既是「安装核心」也是解压包内的安装脚本。
模型下载源按顺序尝试：ModelScope → hf-mirror → HuggingFace 官方。
支持断点续传：中断后重跑会接着下。
"""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile

def _app_dir():
    """PyInstaller 单文件模式把资源解到 sys._MEIPASS；直接跑脚本时是本文件目录。"""
    meipass = getattr(sys, "_MEIPASS", "")
    if meipass and os.path.isdir(meipass):
        return meipass
    return os.path.dirname(os.path.abspath(__file__))


HERE = _app_dir()
ROOT = os.path.dirname(HERE)
PAYLOAD = os.path.join(HERE, "payload")

# 给 Resolve 用的纯 ASCII 目录联接入口（安装目录含中文时才用得上）。
# 名字刻意避开已存在的同名真实目录，免得撞车。
ASCII_LINK = "D:" + chr(92) + "AsrDirectLink"

ASR_REPO = "Qwen/Qwen3-ASR-1.7B-hf"
ALIGNER_REPO = "Qwen/Qwen3-ForcedAligner-0.6B-hf"
# ★ 0.6B 小模型：面板上的「识别模型」二选一要它。
#   准 1.7B 快不了多少，但 8 GB 卡上它不跟 Resolve 抢显存（换页是慢的根因）。
#   下不到不算安装失败 —— 只是面板上暂时选不了 0.6B。
ASR_SMALL_REPO = "Qwen/Qwen3-ASR-0.6B-hf"
SMALL_FILES = [
    "config.json", "generation_config.json", "tokenizer.json",
    "tokenizer_config.json", "preprocessor_config.json", "processor_config.json",
    "chat_template.json", "chat_template.jinja", "vocab.json", "merges.txt",
    "special_tokens_map.json", "added_tokens.json", "preprocessor_config.json",
]
WEIGHT = "model.safetensors"
UA = {"User-Agent": "Mozilla/5.0 AsrDirectInstaller"}


def sha256_file(path):
    """流式计算文件 SHA-256（十六进制小写）。"""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ── 下载完整性固定值（SHA-256）──────────────────────────────────────────
# 来源：发布时对上游仓库文件实测可用的三份模型文件（SHA-256）。
# 下载完成后逐文件比对；不一致就删掉换下一个镜像重下，三个镜像都不符则判缺失。
# 上游若更新了模型文件，需同步更新这张表（否则日志会明确报“SHA-256 校验失败”）。
MODEL_SHA256 = {
    "Qwen/Qwen3-ASR-1.7B-hf": {
        "model.safetensors": "2db53c7d81bd9b8cbc6a074e89be2c968a0d373fb4ee68bb1b1e14f7042dfee1",
        "config.json": "117ac8e63e2af7cae3665e5a632d6eb03f5f384915519ceb6403c15ec6533f63",
        "generation_config.json": "9939fc9388b79bd70757f938b87381e817173d6a6158f5af6506c0b73e775c3c",
        "processor_config.json": "bc0b230081b44e629dd5b9045b78495615c1831b4b9f4cffe97bd37e82a6156a",
        "tokenizer.json": "fe1fad59be22a41ee293363fcf95fdedbc7c93f3b49270b1d2e18bd1399a7a05",
        "tokenizer_config.json": "945e980986de2ca7768f3326bfdbb4fbea3406f972b8ae0be233089f2b253c11",
        "chat_template.jinja": "f50e6b694fbf4a683206e37869990d68333fe95d285730f084c838a34b0d98c2",
        "configuration.json": "0657e261c850f8d368b4da948a15279089f3484d40c152cc07fb4e9d1727ca3d",
    },
    "Qwen/Qwen3-ASR-0.6B-hf": {
        "model.safetensors": "d3f212dd20abecd315d830bc54ae3865e56ebfc3276484e57b771288ba27fd35",
        "config.json": "9eecf6f1b383e343889c2e6010e632590fa57d4bc678e151c7d6a160a0dfb04a",
        "generation_config.json": "9939fc9388b79bd70757f938b87381e817173d6a6158f5af6506c0b73e775c3c",
        "processor_config.json": "bc0b230081b44e629dd5b9045b78495615c1831b4b9f4cffe97bd37e82a6156a",
        "tokenizer.json": "fe1fad59be22a41ee293363fcf95fdedbc7c93f3b49270b1d2e18bd1399a7a05",
        "tokenizer_config.json": "945e980986de2ca7768f3326bfdbb4fbea3406f972b8ae0be233089f2b253c11",
        "chat_template.jinja": "f50e6b694fbf4a683206e37869990d68333fe95d285730f084c838a34b0d98c2",
        "configuration.json": "0657e261c850f8d368b4da948a15279089f3484d40c152cc07fb4e9d1727ca3d",
    },
    "Qwen/Qwen3-ForcedAligner-0.6B-hf": {
        "model.safetensors": "00568245ceca5af1991d28562a75fe1ddc9bfeb041c27fda66947ea05c47fb86",
        "config.json": "82ac390b36a8f80c5a0c4e202367debd149e5d8c30abe4cf5eed439101b1c5ce",
        "processor_config.json": "bc0b230081b44e629dd5b9045b78495615c1831b4b9f4cffe97bd37e82a6156a",
        "tokenizer.json": "cadfb9cbd9ff8f4e309075ec6a71b063295ff796afb4b5dbc0fd2873fbb301f2",
        "tokenizer_config.json": "945e980986de2ca7768f3326bfdbb4fbea3406f972b8ae0be233089f2b253c11",
        "chat_template.jinja": "59b5ae119bda7c00089bba5f49af775791ea67c7aeb7d2b828cddda9463121bf",
        "configuration.json": "0657e261c850f8d368b4da948a15279089f3484d40c152cc07fb4e9d1727ca3d",
    },
}

MIRRORS = [
    ("ModelScope", "https://www.modelscope.cn/models/%s/resolve/master/"),
    ("hf-mirror", "https://hf-mirror.com/%s/resolve/main/"),
    ("HuggingFace", "https://huggingface.co/%s/resolve/main/"),
]

# ── Python 运行时 ──────────────────────────────────────────────────────────
# 用 embeddable 版：免安装、约 11 MB、不写注册表、不需要管理员权限。
# 装到 <安装目录>\runtime，pip 的脚本会落到 runtime\Scripts\。
PY_VER = "3.12.9"
EMBED_MIRRORS = [
    ("npmmirror",
     "https://registry.npmmirror.com/-/binary/python/%s/python-%s-embed-amd64.zip"),
    ("python.org",
     "https://www.python.org/ftp/python/%s/python-%s-embed-amd64.zip"),
    ("清华镜像",
     "https://mirrors.tuna.tsinghua.edu.cn/python/%s/python-%s-embed-amd64.zip"),
]
GET_PIP_URL = "https://bootstrap.pypa.io/get-pip.py"
PIP_INDEX = "https://pypi.tuna.tsinghua.edu.cn/simple"
# 推理引擎需要的第三方包（torch 单独按 GPU/CPU 通道装）
# ★ jieba 是转录分词用的：Resolve 的转录面板按【词】搜索，切成单字就得
#   输入「晚 上」才能搜到「晚上」。以前 jieba 没写进这个清单，装好的机器
#   上永远退成单字切分（transcription.py:_cut_cjk 的退路），
#   专有名词还会被切碎 —— 整个按词搜索的能力等于没有。
RUNTIME_PKGS = [
    "numpy", "soundfile", "imageio-ffmpeg",
    "transformers", "safetensors", "silero-vad",
    "jieba",
]
# torch 通道：先 GPU（cu126 对 525+ 驱动兼容面最广），失败退 CPU
TORCH_CPU = "https://download.pytorch.org/whl/cpu"


def gpu_compute_cap():
    """读显卡计算能力（nvidia-smi 支持 compute_cap 字段时才拿得到）。"""
    try:
        r = subprocess.run(["nvidia-smi", "--query-gpu=compute_cap",
                            "--format=csv,noheader"],
                           capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    lines = (r.stdout or b"").decode("utf-8", "replace").strip().splitlines()
    try:
        return float(lines[0].strip())
    except (IndexError, ValueError):
        return None


def torch_channels():
    """按显卡架构选 torch 通道。

    ★ Blackwell（RTX 50 系，CC 12.0 / sm_120）必须用 cu13x：cu126 包里没有
      sm_120 内核，`import torch` 照样成功、`torch.cuda.is_available()` 也返回 True，
      但一做运算就抛 "no kernel image is available" —— 表现为"装了 GPU 版却用不了 GPU"。
      所以这里按 CC 排序，下面还要用真实 kernel 验证。
    """
    cc = gpu_compute_cap()
    chans = []
    if cc is not None and cc >= 12.0:
        chans.append(("cu130 官方（Blackwell/sm_120）",
                      "https://download.pytorch.org/whl/cu130"))
    chans.append(("cu126 官方", "https://download.pytorch.org/whl/cu126"))
    chans.append(("cu126 上海交大", "https://mirror.sjtu.edu.cn/pytorch-wheels/cu126/"))
    return chans

RESOLVE_UTIL = os.path.join(
    os.environ.get("PROGRAMDATA", r"C:\ProgramData"),
    r"Blackmagic Design\DaVinci Resolve\Fusion\Scripts\Utility")
# 菜单默认只装中文名一项，直接落在 Utility 根目录（文件名即菜单显示名）。
# 历史入口（旧目录 / 英文名 / 其它旧名）装菜单时一并清理，避免菜单出现两项。
MENU_LUA = "AsrDirect.lua"
# 旧版 VoiceSwap 的菜单「转写替换.lua」保留不动：这里不清任何历史入口
LEGACY_MENU_DIRS = ()
LEGACY_MENU_FILES = ()


def log(msg=""):
    print(msg, flush=True)


def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return "%.1f %s" % (n, unit) if unit != "B" else "%d B" % n
        n /= 1024.0


def _is_reparse(path):
    """junction 不是 symlink：要看 FILE_ATTRIBUTE_REPARSE_POINT。
    ★ 用 lstat：目标已被删掉的"悬空 junction"也能识别。"""
    try:
        return bool(os.lstat(path).st_file_attributes & 0x400)
    except (OSError, AttributeError):
        return False


def is_junction(path):
    try:
        return os.path.isdir(path) and _is_reparse(path)
    except OSError:
        return False


def download(url, dst, timeout=30, tries=8):
    """带断点续传的下载。返回 True/False。"""
    for attempt in range(1, tries + 1):
        pos = os.path.getsize(dst) if os.path.exists(dst) else 0
        headers = dict(UA)
        if pos:
            headers["Range"] = "bytes=%d-" % pos
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                total = int(r.headers.get("Content-Length") or 0)
                mode = "ab" if (pos and getattr(r, "status", 200) == 206) else "wb"
                if mode == "wb":
                    pos = 0
                got = pos
                with open(dst, mode) as f:
                    while True:
                        chunk = r.read(1 << 20)
                        if not chunk:
                            break
                        f.write(chunk)
                        got += len(chunk)
                        if total:
                            pct = got * 100 // (pos + total)
                            print("\r    %s  %d%%" % (os.path.basename(dst), pct),
                                  end="", flush=True)
                print()
                # ★ 断流检测：有的镜像会提前 EOF，r.read() 拿到空串就被当成
                #   "下完了"，实际留下一个半截的权重文件（实测 0.6B 的
                #   1.49 GB 权重下到 574 MB 就"完成"了，模型加载后全是垃圾）。
                #   必须拿落盘大小跟服务端声明的长度比一比，差了就接着下。
                if total:
                    now = os.path.getsize(dst)
                    if now < pos + total:
                        if now <= pos:
                            log("    断流且该镜像不支持续传（%d/%d）" % (now, pos + total))
                            return False
                        log("    断流（%d/%d 字节），续传" % (now, pos + total))
                        continue
                return True
        except urllib.error.HTTPError as e:
            if e.code == 416 and pos:
                return True      # 已经下完了
            if e.code == 404:
                return False
            if attempt == tries:
                return False
            time.sleep(1.5 * attempt)
        except (urllib.error.URLError, OSError) as e:
            if attempt == tries:
                log("    下载失败：%s（%s）" % (url, e))
                return False
            time.sleep(1.5 * attempt)
    return False


def _small_file_ok(path, name):
    """小文件完整性检查：非空；较小的 JSON 还要能解析。"""
    try:
        size = os.path.getsize(path)
        if size <= 0:
            return False
        if name.endswith(".json") and size < 8 * 1024 * 1024:
            with open(path, "r", encoding="utf-8") as f:
                json.load(f)
        return True
    except (OSError, ValueError):
        return False


def fetch_repo(repo, dst):
    """把一个 HF 仓库下到 dst。返回缺失的文件列表（空 = 完整）。

    已存在的文件不能只凭“非空”就跳过：权重与服务器声明的大小比一比，
    半截的续传、超大的删掉重下；小文件做本地完整性校验，坏了也重下。
    """
    os.makedirs(dst, exist_ok=True)
    missing = []
    pins = MODEL_SHA256.get(repo) or {}
    for f in SMALL_FILES + [WEIGHT]:
        target = os.path.join(dst, f)
        want = 0
        if f == WEIGHT:
            for _name, tpl in MIRRORS:
                want = remote_size((tpl % repo) + f)
                if want:
                    break
        if os.path.isfile(target) and os.path.getsize(target) > 0:
            have = os.path.getsize(target)
            if f == WEIGHT:
                if not want or have == want:
                    continue
                if have > want:
                    log("  %s 大小异常（%d > %d），删除重下" % (f, have, want))
                    try:
                        os.remove(target)
                    except OSError:
                        pass
                else:
                    log("  %s 不完整（%d/%d），续传" % (f, have, want))
            else:
                if _small_file_ok(target, f):
                    continue
                log("  %s 内容损坏或不完整，重下" % f)
                try:
                    os.remove(target)
                except OSError:
                    pass
        ok = False
        for name, tpl in MIRRORS:
            url = (tpl % repo) + f
            log("  [%s] %s" % (name, f))
            if not download(url, target):
                continue
            if f == WEIGHT:
                if want:
                    have = os.path.getsize(target) if os.path.isfile(target) else 0
                    if have != want:
                        log("  %s 下载后大小仍不符（%d/%d）" % (f, have, want))
                        if have > want:
                            try:
                                os.remove(target)
                            except OSError:
                                pass
                        continue
                exp = pins.get(f)
                if exp:
                    got = sha256_file(target)
                    if got.lower() != exp.lower():
                        log("  %s SHA-256 校验失败（%s…），删除并换源重下"
                            % (f, got[:12]))
                        try:
                            os.remove(target)
                        except OSError:
                            pass
                        continue
                ok = True
                break
            if not _small_file_ok(target, f):
                log("  %s 下载后校验失败" % f)
                try:
                    os.remove(target)
                except OSError:
                    pass
                continue
            exp = pins.get(f)
            if exp:
                got = sha256_file(target)
                if got.lower() != exp.lower():
                    log("  %s SHA-256 校验失败（%s…），删除并换源重下"
                        % (f, got[:12]))
                    try:
                        os.remove(target)
                    except OSError:
                        pass
                    continue
            ok = True
            break
        if not ok:
            missing.append(f)
    return missing


def remote_size(url):
    """问服务器这个文件多大（字节）；拿不到返回 0。"""
    try:
        req = urllib.request.Request(url, method="HEAD", headers=dict(UA))
        with urllib.request.urlopen(req, timeout=30) as r:
            return int(r.headers.get("Content-Length") or 0)
    except Exception:
        return 0


def verify_model(dst, repo=None):
    cfg = os.path.join(dst, "config.json")
    if not os.path.isfile(cfg):
        return "缺 config.json"
    try:
        with open(cfg, "r", encoding="utf-8") as f:
            json.load(f)
    except (OSError, ValueError):
        return "config.json 不是合法 JSON"
    # 其它已存在的小文件也要体面：截断/损坏的 JSON 不该被当完整留下
    for f in SMALL_FILES:
        p = os.path.join(dst, f)
        if os.path.isfile(p) and not _small_file_ok(p, f):
            return "%s 损坏或不完整" % f
    w = os.path.join(dst, WEIGHT)
    if not os.path.isfile(w):
        return "权重缺失"
    size = os.path.getsize(w)
    if size < 50 * 1024 * 1024:
        return "权重太小"
    # ★ 跟服务器声明的大小对一次：镜像提前 EOF 也会返回"下载成功"，
    #   半截的权重文件比没有更糟（能加载但全是垃圾）。
    if repo:
        want = 0
        for name, tpl in MIRRORS:
            want = remote_size((tpl % repo) + WEIGHT)
            if want:
                break
        if want and size != want:
            return "权重不完整（%.0f MB / 期望 %.0f MB）" % (size / 1048576.0,
                                                           want / 1048576.0)
    return ""




def harden_state_dir(base):
    """收紧 state 目录权限：去掉继承，只留当前用户 / SYSTEM / Administrators 完全控制。

    本地信任边界是 state/（钩子命令 JSON、注入词表都经它中转）；同一台机器上的其他
    标准用户默认可能拥有继承读权限。Windows 用 icacls，按 SID 授权避免系统语言差异；
    失败只记日志不阻断安装（非 Windows 或 icacls 不可用时返回 False）。
    """
    if os.name != "nt":
        return False
    state = os.path.join(base, "state")
    if not os.path.isdir(state):
        return False
    user = (os.environ.get("USERNAME") or "").strip()
    dom = (os.environ.get("USERDOMAIN") or "").strip()
    if not user:
        return False
    who = ("%s\\%s" % (dom, user)) if dom else user
    args = ["icacls", state, "/inheritance:r",
            "/grant:r", who + ":(OI)(CI)F",
            "/grant:r", "*S-1-5-18:(OI)(CI)F",
            "/grant:r", "*S-1-5-32-544:(OI)(CI)F",
            "/T", "/C", "/Q"]
    try:
        r = subprocess.run(args, capture_output=True, timeout=120)
        if r.returncode != 0:
            log("      收紧 state 目录权限失败（icacls 退出码 %s）" % r.returncode)
            return False
        return True
    except (OSError, subprocess.SubprocessError) as e:
        log("      收紧 state 目录权限跳过：%s" % e)
        return False


def deploy(base):
    """铺程序文件。payload 存在就用 payload，否则从项目目录（本文件所在目录）拷。"""
    src = PAYLOAD if os.path.isdir(PAYLOAD) else HERE
    core_dst = os.path.join(base, "core")
    for d in (core_dst, os.path.join(base, "state"),
              os.path.join(base, "logs"), os.path.join(base, "output")):
        os.makedirs(d, exist_ok=True)
    harden_state_dir(base)

    copied = 0
    src_dir = os.path.join(src, "core")
    if os.path.isdir(src_dir):
        for fn in os.listdir(src_dir):
            if not (fn.endswith(".py") or fn.endswith(".js")):
                continue
            sp = os.path.join(src_dir, fn)
            dp = os.path.join(core_dst, fn)
            if os.path.abspath(sp) == os.path.abspath(dp):
                continue
            shutil.copy2(sp, dp)
            copied += 1
    # jieba 的分词词典（transcription.py:_userdict_words 读 core\userdict.txt）：
    # 缺了专有名词会被切碎（"金铲铲" → "金铲"+"铲"）。
    # 用户自己改过就别覆盖，只在缺失时补一份默认的。
    ud_src = os.path.join(src, "core", "userdict.txt")
    ud_dst = os.path.join(core_dst, "userdict.txt")
    if os.path.isfile(ud_src) and not os.path.exists(ud_dst):
        shutil.copy2(ud_src, ud_dst)
        copied += 1
    # 纠正词典：面板的「编辑词典」直接打开安装目录里的这一份。
    # 以前安装器不建它 —— 用户第一次点就是"找不到词典文件"。
    # 模板从刚铺好的 core\textfix 里取（单一来源）；用户写过的绝不覆盖。
    try:
        if core_dst not in sys.path:
            sys.path.insert(0, core_dst)
        import textfix as _tf
        _dp, _made = _tf.ensure(os.path.join(base, "纠正词典.txt"))
        if _made:
            copied += 1
    except Exception as e:
        log("      建纠正词典.txt 失败（面板里可以手动新建）：%s" % e)
    # 控制面板 / 随 DaVinci 启停监视器 / 启动脚本：从 payload 或项目目录拷到安装目录根
    for _extra in ("AsrDirect.lua", "AsrDirectWatcher.vbs", "run.cmd"):
        _s = os.path.join(src, _extra)
        _d = os.path.join(base, _extra)
        if os.path.isfile(_s) and os.path.abspath(_s) != os.path.abspath(_d):
            shutil.copy2(_s, _d)
            copied += 1
    cfg = os.path.join(base, "config.json")
    if not os.path.exists(cfg):
        tpl = os.path.join(src, "config.example.json")
        if os.path.isfile(tpl):
            shutil.copy2(tpl, cfg)
        else:
            with open(cfg, "w", encoding="utf-8") as f:
                json.dump({"enabled": True, "check_sec": 10, "chars": 14,
                           "model": "", "asr_model": "0.6b", "asr_batch": "auto",
                           "asr_lang": "Chinese", "asr_prompt": "",
                           "align_device": "gpu", "idle_unload_sec": 1800,
                           "refresh_mode": "timeline", "dict_fix": True,
                           "dict_groups": [], "strip_punct": True,
                           "srt_export": True, "direct_inject": True,
                           "auto_exit_with_resolve": True,
                           "aiassist": True, "subsync": True,
                           "subsync_track": ""},
                          f, ensure_ascii=False, indent=1)
    return copied



def _set_lua_root(lua, root):
    """把面板里的 ROOT 常量换成实际安装目录。

    只认 local ROOT = os.getenv("ASRDIRECT_HOME") or "..." 那一行，
    整行重写：重复调用幂等（做字符串前缀替换会越替越长）。
    """
    bs = chr(92)
    lit = root.replace(bs, bs + bs)
    marker = 'local ROOT = os.getenv("ASRDIRECT_HOME") or "'
    out = []
    hit = False
    for line in lua.splitlines(True):
        i = line.find(marker)
        if i >= 0:
            j = line.find('"', i + len(marker))
            if j >= 0:
                line = line[:i + len(marker)] + lit + line[j:]
                hit = True
        out.append(line)
    if not hit:
        log("  !! AsrDirect.lua 里没找到 ROOT 定义，面板可能指向旧路径")
    return "".join(out)

def ensure_ascii_link(base):
    """安装目录含非 ASCII 字符时，建一个纯 ASCII 的目录联接指过去。

    Resolve 的 os.execute 走 ANSI 通道：UTF-8 的中文路径会被 GBK 拆成乱码、
    命令静默失败（实测 CreateProcessA 返回成功但命令找不到路径）。
    所以面板与开机自启一律走 ASCII 入口，真实目录名可以带中文。
    纯 ASCII 目录直接返回原路径，不用绕。
    """
    try:
        base.encode("ascii")
        return base
    except UnicodeEncodeError:
        pass
    if is_junction(ASCII_LINK):
        return ASCII_LINK
    if os.path.exists(ASCII_LINK):
        log("  !! %s 已存在但不是联接，跳过 ASCII 入口" % ASCII_LINK)
        return base
    try:
        # 不经过 cmd.exe：安装路径若含 & / | 等字符会被 cmd 当成命令分隔符。
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(base, ASCII_LINK)
        else:
            os.symlink(base, ASCII_LINK, target_is_directory=True)
        log("      ASCII 入口：%s -> %s" % (ASCII_LINK, base))
        return ASCII_LINK
    except (OSError, ImportError) as e:
        log("  建 ASCII 入口失败：%s -> %s（%s）" % (ASCII_LINK, base, e))
        log("  !! Resolve 面板里的启动按钮可能不可用，请手动建该联接。")
        return base


def has_nvidia():
    """检测本机是否有 NVIDIA 显卡：nvidia-smi -L 能列出设备才算有。"""
    try:
        r = subprocess.run(["nvidia-smi", "-L"], capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0 and b"GPU 0" in r.stdout


def py_exe(runtime):
    """运行时里的解释器：embeddable 在 runtime\\python.exe，venv 在 runtime\\Scripts\\python.exe。"""
    for p in (os.path.join(runtime, "python.exe"),
              os.path.join(runtime, "Scripts", "python.exe")):
        if os.path.isfile(p):
            return p
    return None


def _run(cmd, timeout=7200):
    """跑子进程，输出直接透传到控制台。返回退出码。"""
    try:
        return subprocess.run(cmd, timeout=timeout).returncode
    except subprocess.TimeoutExpired:
        log("      !! 超时（%d 秒）：%s …" % (timeout, " ".join(cmd[:4])))
        return 124
    except OSError as e:
        log("      !! 无法执行：%s" % e)
        return 127


def _check_python(py):
    """确认这个 python.exe 能跑且是 3.12。"""
    try:
        r = subprocess.run([py, "-c", "import sys;print(sys.version_info[:2])"],
                           capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0 and b"(3, 12)" in r.stdout


def _has_pip(py):
    try:
        return subprocess.run([py, "-m", "pip", "--version"],
                              capture_output=True, timeout=60).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _probe(py, code, timeout=180):
    """在运行时里执行一段代码，返回 (成功, 输出)。"""
    try:
        r = subprocess.run([py, "-c", code], capture_output=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return False, ""
    out = (r.stdout or b"").decode("utf-8", "replace").strip()
    return r.returncode == 0, out


def _patch_pth(runtime):
    """embeddable 自带 ._pth 把 site 注释掉了，pip 装的包会看不见。
    这里取消注释、补上 site-packages，再补一行 import site。"""
    try:
        names = [n for n in os.listdir(runtime) if n.endswith("._pth")]
    except OSError:
        return None
    if not names:
        return None
    p = os.path.join(runtime, names[0])
    try:
        with open(p, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return None
    keep = [ln for ln in lines if ln.strip() not in ("#import site", "import site")]
    for extra in ("Lib\\site-packages", "import site"):
        if extra not in [x.strip() for x in keep]:
            keep.append(extra)
    try:
        with open(p, "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(keep) + "\n")
    except OSError:
        return None
    return p


def deploy_runtime(runtime, with_torch=True):
    """把 Python 3.12 运行时装进 runtime 目录。
    返回空字符串表示成功，否则返回失败原因。"""
    os.makedirs(runtime, exist_ok=True)
    py = py_exe(runtime)
    if py and _check_python(py):
        log("      已存在：%s" % py)
    else:
        log("      下载 Python %s embeddable…" % PY_VER)
        zpath = os.path.join(runtime, "python-embed.zip")
        ok = False
        for name, tpl in EMBED_MIRRORS:
            url = tpl % (PY_VER, PY_VER)
            log("      [%s] %s" % (name, os.path.basename(url)))
            if download(url, zpath, timeout=60):
                ok = True
                break
        if not ok:
            return "Python 运行时下载失败（三个镜像都不通）"
        try:
            with zipfile.ZipFile(zpath) as z:
                bad = z.testzip()
                if bad:
                    return "运行时压缩包损坏：%s" % bad
                z.extractall(runtime)
        except (OSError, zipfile.BadZipFile) as e:
            return "运行时解压失败：%s" % e
        finally:
            try:
                os.remove(zpath)
            except OSError:
                pass
        _patch_pth(runtime)
        py = py_exe(runtime)
        if not py or not _check_python(py):
            return "运行时不可用：解压后没有可执行的 python.exe"
        log("      运行时就绪：%s" % py)

    if not _has_pip(py):
        log("      安装 pip…")
        gp = os.path.join(runtime, "get-pip.py")
        if not download(GET_PIP_URL, gp, timeout=60):
            return "get-pip.py 下载失败"
        rc = _run([py, gp, "--no-warn-script-location"], timeout=900)
        try:
            os.remove(gp)
        except OSError:
            pass
        if rc != 0 or not _has_pip(py):
            return "pip 安装失败（退出码 %s）" % rc

    # 已有运行时且核心依赖齐全：直接复用，避免每次安装都重装 torch
    ok_ready, _ready_info = _probe(
        py, "import torch,transformers,silero_vad,numpy,soundfile,imageio_ffmpeg,jieba;print('ok')",
        timeout=300)
    if ok_ready:
        log("      运行时与依赖已就绪")
        return ""

    if not with_torch:
        log("      跳过 torch（--skip-torch）")
        return ""

    cc = gpu_compute_cap()
    log("      安装 torch（%s）…" % (
        "检测到 NVIDIA 显卡%s，走 GPU 通道" % ("，计算能力 CC %.1f" % cc if cc else "")
        if has_nvidia() else "未检测到 NVIDIA 显卡，装 CPU 版"))
    # 真实 kernel 验证：只 import 通过不算数（cu126 在 Blackwell 上就是"假成功"）
    GPU_PROBE = ("import torch;x=torch.randn(4,device='cuda');"
                 "print('gpu-kernel-ok',float(x.sum()))")
    torch_ok = False
    if has_nvidia():
        for label, idx in torch_channels():
            log("      [%s]" % label)
            rc = _run([py, "-m", "pip", "install", "--no-warn-script-location",
                       "--index-url", idx, "torch"], timeout=5400)
            if rc != 0 or not _probe(py, "import torch")[0]:
                log("      !! 该通道失败，试下一个")
                continue
            ok_run, out = _probe(py, GPU_PROBE, timeout=300)
            if ok_run:
                torch_ok = True
                break
            log("      !! 能导入但 GPU 运算不可用（%s），换下一个通道"
                % (out or "no kernel image")[:80])
    if not torch_ok:
        rc = _run([py, "-m", "pip", "install", "--no-warn-script-location",
                   "--index-url", TORCH_CPU, "torch"], timeout=5400)
        if rc != 0 and not _probe(py, "import torch")[0]:
            return "torch 安装失败（退出码 %s）" % rc
    ok, info = _probe(py, "import torch;print(torch.__version__,"
                          "'| cuda:',torch.cuda.is_available())")
    log("      torch：%s" % (info if ok else "已安装但导入失败"))

    log("      安装推理依赖…")
    rc = _run([py, "-m", "pip", "install", "--no-warn-script-location",
               "-i", PIP_INDEX, "--upgrade-strategy", "only-if-needed"]
              + RUNTIME_PKGS, timeout=3600)
    if rc != 0:
        return "推理依赖安装失败（退出码 %s）" % rc

    ok, _ = _probe(py, "import torch,transformers,silero_vad,numpy,soundfile,"
                       "imageio_ffmpeg,jieba;print('ok')", timeout=300)
    if not ok:
        return "依赖装完但导入校验不通过（缺包或版本冲突）"
    log("      导入校验通过")
    return ""


def write_paths(base, models, runtime, core_dir=None):
    p = os.path.join(core_dir or os.path.join(base, "core"), "paths.json")
    data = {
        "root": base,
        "models": models,
        "runtime": runtime,
        "output": os.path.join(base, "output"),
        "note": "由安装器写入；改这里等于改模型/运行时位置",
    }
    with open(p, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    return p


def install_menu(base, alias):
    """把面板装进 Resolve 脚本目录。失败只返回 False，不让安装中断。"""
    src = os.path.join(base, "AsrDirect.lua")
    if not os.path.isfile(src):
        return False
    # 把面板里的 ROOT 默认值替换成实际安装路径
    try:
        os.makedirs(RESOLVE_UTIL, exist_ok=True)
        with open(src, encoding="utf-8") as f:
            lua = f.read()
        lua = _set_lua_root(lua, alias)
        # 先清历史入口，避免菜单里同时出现两项。
        for d in LEGACY_MENU_DIRS:
            p = os.path.join(RESOLVE_UTIL, d)
            if os.path.isdir(p):
                shutil.rmtree(p, ignore_errors=True)
        for fn in LEGACY_MENU_FILES:
            p = os.path.join(RESOLVE_UTIL, fn)
            if os.path.isfile(p):
                try:
                    os.remove(p)
                except OSError:
                    pass
        with open(os.path.join(RESOLVE_UTIL, MENU_LUA), "w",
                  encoding="utf-8", newline="\n") as f:
            f.write(lua)
    except OSError as e:
        log("      写 Resolve 菜单失败：%s: %s" % (type(e).__name__, e))
        return False
    return True


def install_watcher_autostart(base, alias):
    """安装「随 DaVinci 启停」监视器到登录启动目录：Resolve 打开自动拉起守护，
    关闭后守护自动退出。模板 AsrDirectWatcher.vbs 位于安装目录。"""
    startup = os.path.join(os.environ.get("APPDATA", ""),
                           r"Microsoft\Windows\Start Menu\Programs\Startup")
    if not os.path.isdir(startup):
        return False
    py = find_python(alias)
    daemon = os.path.join(alias, "core", "daemon.py")
    tpl_path = os.path.join(alias, "AsrDirectWatcher.vbs")
    if not py or not os.path.isfile(daemon) or not os.path.isfile(tpl_path):
        return False
    try:
        with open(tpl_path, "r", encoding="utf-8") as f:
            tpl = f.read()
    except OSError:
        return False
    vbs = (tpl.replace("@@ROOT@@", alias)
              .replace("@@PY@@", py)
              .replace("@@DAEMON@@", daemon))
    try:
        with open(os.path.join(startup, "AsrDirectWatcher.vbs"), "w",
                  encoding="ascii", newline="") as f:
            f.write(vbs)
    except UnicodeEncodeError:
        log("  !! 监视器脚本里还有非 ASCII 字符，写不了"
            "（安装目录路径得是纯 ASCII，或 ASCII 联接建失败）")
        return False
    return True


def resolve_is_running():
    """Resolve.exe 是否在进程表里（安装器判断要不要立刻起守护）。"""
    try:
        si, flags = None, 0
        if os.name == "nt":
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 0
            flags = 0x08000000
        r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq Resolve.exe", "/NH"],
                           capture_output=True, timeout=10, startupinfo=si,
                           creationflags=flags)
        return b"Resolve.exe" in (r.stdout or b"")
    except Exception:
        return False


def remove_boot_autostart():
    """删掉 AsrDirect 的登录启动项（后台常驻 Daemon.vbs 与随 Resolve 启停 Watcher.vbs；
    不碰旧 VoiceSwap 的自启）。"""
    startup = os.path.join(os.environ.get("APPDATA", ""),
                           r"Microsoft\Windows\Start Menu\Programs\Startup")
    removed = False
    for name in ("AsrDirectDaemon.vbs", "AsrDirectWatcher.vbs"):
        p = os.path.join(startup, name)
        try:
            if os.path.isfile(p):
                os.remove(p)
                removed = True
        except OSError:
            pass
    return removed


def find_python(base):
    """找运行时的解释器：venv 在 runtime\\Scripts\\，embeddable 在 runtime\\ 根下。"""
    cands = [
        os.path.join(base, "runtime", "Scripts", "pythonw.exe"),
        os.path.join(base, "runtime", "Scripts", "python.exe"),
        os.path.join(base, "runtime", "pythonw.exe"),
        os.path.join(base, "runtime", "python.exe"),
    ]
    env = os.environ.get("ASRDIRECT_PYTHON") or os.environ.get("VOICESWAP_PYTHON")
    if env:
        cands.append(env)
    for p in cands:
        if os.path.isfile(p):
            return p
    return None


def _node_dirs():
    """候选 Node 运行时来源目录（含 node.exe 与 frida 模块），不写死用户名路径。"""
    out = []
    env = (os.environ.get("ASRDIRECT_NODE_SRC") or "").strip()
    if env:
        out.append(env)
    node_env = (os.environ.get("ASRDIRECT_NODE") or "").strip()
    if node_env:
        out.append(os.path.dirname(node_env))
    frida_env = (os.environ.get("ASRDIRECT_FRIDA_MODULE") or "").strip()
    if frida_env:
        p = os.path.abspath(frida_env)
        for _ in range(5):
            out.append(p)
            np = os.path.dirname(p)
            if np == p:
                break
            p = np
    if os.path.isdir(PAYLOAD):
        out.append(os.path.join(PAYLOAD, "node"))
    out.append(os.path.join(HERE, "node"))
    local = (os.environ.get("LOCALAPPDATA") or "").strip()
    if local:
        out.append(os.path.join(local, "hermes", "node"))
    for env_name in ("ProgramFiles", "ProgramFiles(x86)"):
        pf = (os.environ.get(env_name) or "").strip()
        if pf:
            out.append(os.path.join(pf, "nodejs"))
    w = shutil.which("node")
    if w:
        out.append(os.path.dirname(w))
    seen, uniq = set(), []
    for d in out:
        if not d:
            continue
        k = os.path.normcase(os.path.abspath(d))
        if k not in seen:
            seen.add(k)
            uniq.append(d)
    return uniq


def _find_frida_pkg(node_dir):
    """在候选目录里找 frida 模块目录及其 node_modules 根。返回 (frida_dir, nm_root) 或 None。"""
    env_f = (os.environ.get("ASRDIRECT_FRIDA_MODULE") or "").strip()
    cands = []
    if env_f:
        cands.append(env_f)
        cands.append(os.path.join(env_f, "frida"))
    cands += [
        os.path.join(node_dir, "node_modules", "frida"),
        os.path.join(node_dir, "node_modules", "rea-agents", "node_modules", "frida"),
        os.path.join(node_dir, "frida"),
    ]
    for cd in cands:
        if cd and os.path.isfile(os.path.join(cd, "package.json")):
            parent = os.path.dirname(os.path.abspath(cd))
            if os.path.basename(parent).lower() == "node_modules":
                nm_root = parent
            elif os.path.basename(os.path.dirname(parent)).lower() == "node_modules":
                nm_root = os.path.dirname(parent)
            else:
                nm_root = parent
            return os.path.abspath(cd), nm_root
    return None


def ensure_node(base):
    """注入运行时：Node + Frida（node\node.exe + node\node_modules\frida）。
    已存在就跳过；缺失时从环境变量/本机常见安装位置/项目目录复制。"""
    nd = os.path.join(base, "node")
    node = os.path.join(nd, "node.exe")
    fr_pkg = os.path.join(nd, "node_modules", "frida", "package.json")
    if os.path.isfile(node) and os.path.isfile(fr_pkg):
        log("      Node + Frida：已就绪")
        return True
    srcs = _node_dirs()
    for src in srcs:
        if os.path.abspath(src) == os.path.abspath(nd):
            continue
        sn = os.path.join(src, "node.exe")
        if not os.path.isfile(sn):
            continue
        fp = _find_frida_pkg(src)
        if not fp:
            continue
        fdir, nm_root = fp
        try:
            os.makedirs(os.path.join(nd, "node_modules"), exist_ok=True)
            if not os.path.isfile(node):
                shutil.copy2(sn, node)
            df = os.path.join(nd, "node_modules", "frida")
            if not os.path.isdir(df):
                shutil.copytree(fdir, df)
            for pkg in ("bindings", "file-uri-to-path", "minimatch",
                        "brace-expansion", "balanced-match"):
                s = os.path.join(nm_root, pkg)
                d = os.path.join(nd, "node_modules", pkg)
                if os.path.isdir(s) and not os.path.isdir(d):
                    shutil.copytree(s, d)
            if os.path.isfile(fr_pkg):
                log("      Node + Frida：已从 %s 复制" % src)
                return True
        except OSError as ex:
            log("      !! 复制 Node/Frida 失败：%s" % ex)
    log("      !! 缺少 Node + Frida 注入运行时（%s）；请把 node.exe 与 node_modules\\frida 放到该目录，或设置 ASRDIRECT_NODE_SRC" % nd)
    return False


def do_uninstall(a, cleanup_only=False):
    """卸载：停守护 → 删菜单/自启 → 删程序文件 →（可选）删模型 → 删目录。"""
    base = os.path.abspath(a.base)
    # ★ 模型目录以 paths.json 为准（安装时可能指到别处，比如共用别的插件）
    models = a.models_dir
    if not models:
        try:
            with open(os.path.join(base, "core", "paths.json"),
                      encoding="utf-8") as f:
                models = json.load(f).get("models") or ""
        except (OSError, ValueError):
            models = ""
    if not models:
        models = os.path.join(base, "models")
    if not a.yes:
        print("即将卸载：%s" % base)
        if a.remove_models:
            print("  模型也会删除：%s" % models)
        else:
            print("  模型保留：%s" % models)
        if input("确认？(y/N) ").strip().lower() not in ("y", "yes"):
            print("已取消")
            return 0

    log("[1/5] 停守护进程…")
    try:
        with open(os.path.join(base, "STOP"), "w", encoding="utf-8") as f:
            f.write("1")
    except OSError:
        pass
    pidf = os.path.join(base, "state", "daemon.pid")
    time.sleep(2)
    if os.path.isfile(pidf):
        try:
            with open(pidf, encoding="utf-8") as f:
                pid = f.read().strip()
            if pid.isdigit():
                subprocess.run(["taskkill", "/PID", pid, "/F"],
                               capture_output=True)
                log("      已结束进程 %s" % pid)
        except (OSError, ValueError):
            pass
    # 直接注入代理（Frida）也要停掉，避免卸载时还挂在 Resolve.exe 上
    apidf = os.path.join(base, "state", "direct.pid")
    try:
        with open(apidf, encoding="utf-8") as f:
            apid = f.read().strip()
        if apid.isdigit():
            subprocess.run(["taskkill", "/PID", apid, "/T", "/F"],
                           capture_output=True)
            log("      已结束直接注入代理 %s" % apid)
    except (OSError, ValueError):
        pass
    try:
        with open(os.path.join(base, "state", "direct.stop"), "w",
                  encoding="utf-8") as f:
            f.write("stop\n")
    except OSError:
        pass
    time.sleep(1)

    log("[2/5] 删菜单 / 开机自启…")
    # 只删本项目菜单项，不能 rmtree 整个 Utility（那里还有别的 Resolve 脚本）。
    for d in LEGACY_MENU_DIRS:
        p = os.path.join(RESOLVE_UTIL, d)
        if os.path.isdir(p):
            shutil.rmtree(p, ignore_errors=True)
            log("      %s" % p)
    for fn in (MENU_LUA,) + LEGACY_MENU_FILES:
        p = os.path.join(RESOLVE_UTIL, fn)
        if os.path.isfile(p):
            try:
                os.remove(p)
                log("      %s" % p)
            except OSError:
                pass
    startup = os.path.join(os.environ.get("APPDATA", ""),
                           r"Microsoft\Windows\Start Menu\Programs\Startup")
    for fn in ("AsrDirectDaemon.vbs", "AsrDirectWatcher.vbs"):
        p = os.path.join(startup, fn)
        if os.path.isfile(p):
            try:
                os.remove(p)
                log("      %s" % fn)
            except OSError:
                pass

    if cleanup_only:
        log("\n菜单与自启已清理（文件留给卸载程序处理）。")
        return 0

    log("[3/5] 删程序文件…")
    for name in ("c", "s", "core", "scripts", "state", "logs", "output", "runtime",
                 "node", "docs"):
        p = os.path.join(base, name)
        if not os.path.exists(p):
            continue
        try:
            if _is_reparse(p):
                os.rmdir(p)          # junction：只删链接，不动目标
            else:
                shutil.rmtree(p, ignore_errors=True)
        except (OSError, AttributeError):
            shutil.rmtree(p, ignore_errors=True)
    for fn in ("VoiceSwap.lua", "AsrDirect.lua", "AsrDirectWatcher.vbs",
               "纠正词典.txt", "launch_resolve.vbs", "run.cmd", "vsctl.cmd",
               "config.json", "config.example.json", "STOP",
               "安装到Resolve菜单.bat", "识别并替换.bat", "剪完重计时.bat",
               "install.bat", "uninstall.bat"):
        try:
            os.remove(os.path.join(base, fn))
        except OSError:
            pass

    log("[4/5] 模型…")
    inside = False
    try:
        inside = os.path.commonpath([os.path.abspath(models), base]) == base
    except ValueError:
        inside = False
    if a.remove_models and os.path.isdir(models) and inside:
        shutil.rmtree(models, ignore_errors=True)
        log("      已删除：%s" % models)
    elif a.remove_models and not inside:
        log("      模型在安装目录之外（%s），不删（可能被别的插件共用）" % models)
    else:
        log("      保留：%s" % models)

    log("[5/5] 收尾…")
    left = [n for n in os.listdir(base)] if os.path.isdir(base) else []
    if left:
        log("      目录里还有：%s（安装器本体，可手动删）" % ", ".join(left))
    else:
        try:
            os.rmdir(base)
            log("      已删除目录：%s" % base)
        except OSError:
            pass
    log("\n卸载完成。重启 Resolve 后菜单即消失。")
    return 0


def start_daemon_now(base):
    """安装完立即在后台启动守护（pythonw 无窗口）；之后由开机自启接管。"""
    state = os.path.join(base, "state")
    try:
        with open(os.path.join(state, "hb.txt"), "r", encoding="utf-8") as f:
            last = float((f.read() or "0").strip() or 0)
        if time.time() - last < 60:
            return True   # 已有守护在跑
    except (OSError, ValueError):
        pass
    py = find_python(base)
    daemon = os.path.join(base, "core", "daemon.py")
    if not py or not os.path.isfile(daemon):
        return False
    si, flags = None, 0
    if os.name == "nt":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0
        flags = 0x08000000
    for _f in (os.path.join(base, "STOP"), os.path.join(state, "daemon.pid")):
        try:
            if _f.endswith("STOP"):
                os.remove(_f)
        except OSError:
            pass
    try:
        subprocess.Popen([py, "-X", "utf8", daemon], cwd=base,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, startupinfo=si,
                         creationflags=flags, close_fds=True)
        time.sleep(2.0)
        return True
    except Exception:
        return False


def main():
    ap = argparse.ArgumentParser(description="AsrDirect 安装器")
    ap.add_argument("--base", default=r"D:\AsrDirect")
    ap.add_argument("--models-dir", default="")
    ap.add_argument("--runtime", default="",
                    help="Python 运行时目录；默认 <安装目录>\\runtime，"
                         "找不到就用环境变量 VOICESWAP_RUNTIME")
    ap.add_argument("--skip-models", action="store_true")
    ap.add_argument("--skip-runtime", action="store_true",
                    help="跳过 Python 运行时与推理依赖部署")
    ap.add_argument("--skip-torch", action="store_true",
                    help="只装 Python 与 pip，不装 torch")
    ap.add_argument("--no-start", action="store_true",
                    help="安装后不在后台启动守护（默认立即启动）")
    ap.add_argument("--yes", action="store_true")
    ap.add_argument("--uninstall", action="store_true", help="卸载")
    ap.add_argument("--remove-models", action="store_true",
                    help="卸载时连模型一起删（默认保留）")
    ap.add_argument("--cleanup", action="store_true",
                    help="只清菜单/自启/停守护（供卸载程序调用）")
    a = ap.parse_args()

    if a.uninstall:
        return do_uninstall(a)
    if a.cleanup:
        return do_uninstall(a, cleanup_only=True)

    base = os.path.abspath(a.base)
    log("安装位置：%s" % base)
    alias = ensure_ascii_link(base)
    if os.path.exists(base) and is_junction(base) and not a.yes:
        log("!! 这个目录是指向别处的 junction（开发用）。")
        log("   要装到别处请用 --base，或加 --yes 强制在目标里写文件。")
        return 2

    models = a.models_dir or os.path.join(base, "models")
    models = os.path.abspath(models)

    log("\n[1/5] 铺程序文件…")
    n = deploy(base)
    log("      复制 %d 个程序文件" % n)

    runtime = a.runtime or os.environ.get("VOICESWAP_RUNTIME") or os.path.join(base, "runtime")
    log("\n[2/5] 写 paths.json…")
    core_dir = os.path.join(base, "core")
    log("      %s" % write_paths(base, models, runtime, core_dir))

    log("\n[3/5] Python 运行时…")
    if a.skip_runtime:
        log("      跳过（--skip-runtime）")
    else:
        err = deploy_runtime(runtime, with_torch=not a.skip_torch)
        if err:
            log("      !! %s" % err)
            return 4

    log("\n[4/5] 模型…")
    if a.skip_models:
        log("      跳过（--skip-models）")
    else:
        for repo in (ASR_REPO, ALIGNER_REPO):
            name = repo.split("/")[-1]
            dst = os.path.join(models, name)
            bad = verify_model(dst, repo) if os.path.isdir(dst) else "未安装"
            if not bad:
                log("      %s 已就绪" % name)
                continue
            log("      %s：%s → 开始下载" % (name, bad))
            missing = fetch_repo(repo, dst)
            bad2 = verify_model(dst, repo)
            if missing or bad2:
                log("      !! %s 不完整：缺 %s / %s" % (name, missing, bad2))
                return 3
            log("      %s 完成" % name)
        # ── 可选：0.6B 小模型（面板上的识别模型二选一）────────────────
        sname = ASR_SMALL_REPO.split("/")[-1]
        sdst = os.path.join(models, sname)
        sbad = verify_model(sdst) if os.path.isdir(sdst) else "未安装"
        if not sbad:
            log("      %s 已就绪" % sname)
        else:
            log("      %s：%s → 开始下载（可选）" % (sname, sbad))
            fetch_repo(ASR_SMALL_REPO, sdst)
            sbad2 = verify_model(sdst, ASR_SMALL_REPO)
            if sbad2:
                log("      %s 不完整（%s）—— 面板上暂时选不了 0.6B" % (sname, sbad2))
            else:
                log("      %s 完成" % sname)

    log("\n[5/5] 集成…")
    ensure_node(base)
    ok_menu = install_menu(base, alias)
    log("      Resolve 脚本菜单：%s（工作区 → 脚本 → AsrDirect）"
        % ("已安装" if ok_menu else "未安装（缺少 AsrDirect.lua）"))
    old_removed = remove_boot_autostart()
    ok_watch = install_watcher_autostart(base, alias)
    log("      随 DaVinci 启停监视器：%s%s"
        % ("已安装（打开 Resolve 自动启动，关闭自动退出）"
           if ok_watch else "未安装（缺少 runtime 或 AsrDirectWatcher.vbs）",
           "；已移除旧开机自启项" if old_removed else ""))
    if a.no_start:
        log("      后台守护：未启动（--no-start）")
    elif resolve_is_running():
        log("      后台守护：%s" % ("已启动" if start_daemon_now(base) else "未启动（已在运行或缺少 runtime）"))
    else:
        log("      后台守护：未启动（Resolve 未运行；在 Resolve 里打开「工作区 → 脚本 → AsrDirect」点启动即可）")
    log("\n完成。AsrDirect 已安装：已设置「随 DaVinci 启停」，打开 Resolve 会自动启动后台、关闭后自动退出；也可在 工作区 → 脚本 → AsrDirect 面板手动控制。")
    log("  程序：%s" % base)
    log("  运行时：%s" % runtime)
    log("  模型：%s" % models)
    return 0


if __name__ == "__main__":
    sys.exit(main())
