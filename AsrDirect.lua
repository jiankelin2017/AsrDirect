-- AsrDirect —— Resolve 脚本菜单插件（工作区 → 脚本 → AsrDirect）
-- 轻量控制面板：显示后台状态，按需启动/停止/立即检查，切换识别模型，开关
-- 「随 DaVinci 启停」（监视器：Resolve 打开自动启动，关闭自动退出）。
-- 真正干活的是后台补丁进程（core\daemon.py + direct_hook.js）；
-- 本脚本只写 state 下的控制信号文件，不直接操作时间线/转录数据。
--
-- 参考了 AsrSubs 与旧版插件的实测结论：
--   · Fusion 控件 StyleSheet 只在控件级生效；禁用不会自动变灰，必须同时换样式
--   · Label 宽度按创建时文本算死，初始文本要写足
--   · 关闭事件按窗口 ID 绑，先 Hide 再 ExitLoop
--   · CheckBox 的 Checked / CheckState 在不同版本兼容性不同，两条路都写

local ui = fu.UIManager
local disp = bmd.UIDispatcher(ui)

local ROOT = os.getenv("ASRDIRECT_HOME") or "D:\\AsrDirect"
local STATE = ROOT .. "\\state"
local STATUS = STATE .. "\\status.lua"
local LOGF = ROOT .. "\\logs\\daemon.log"
local STOPF = ROOT .. "\\STOP"
local CHECKF = ROOT .. "\\CHECK_NOW"
local STARTUP_DIR = (os.getenv("APPDATA") or "") ..
    "\\Microsoft\\Windows\\Start Menu\\Programs\\Startup"
local LEGACY_AUTOSTART = STARTUP_DIR .. "\\AsrDirectDaemon.vbs"  -- 旧后台常驻（已废弃，清理用）
local WATCHER = STARTUP_DIR .. "\\AsrDirectWatcher.vbs"          -- 随 DaVinci 启停（监视器）
local WATCHER_TPL = ROOT .. "\\AsrDirectWatcher.vbs"

local STYLE = {
    primary  = "background-color:#185FA5;color:#FFFFFF;border:none;border-radius:4px;padding:6px 16px;",
    normal   = "background-color:#3A3A3A;color:#E0E0E0;border:1px solid #585858;border-radius:4px;padding:5px 12px;",
    accent   = "background-color:#17423E;color:#9FE1CB;border:1px solid #0F6E56;border-radius:4px;padding:5px 12px;",
    disabled = "background-color:#2E2E2E;color:#6E6E6E;border:1px solid #454545;border-radius:4px;padding:5px 12px;",
    hint     = "color:#9A9A9A;",
    value    = "color:#D8D8D8;",
    log      = "background-color:#1B1B1B;color:#C8C8C8;border:1px solid #3A3A3A;border-radius:6px;padding:8px;",
}

local function file_exists(p)
    if not p or p == "" then return false end
    if type(bmd) == "table" and type(bmd.fileexists) == "function" then
        local ok, r = pcall(bmd.fileexists, p)
        if ok and r == true then return true end
    end
    if io == nil then return false end
    local f = io.open(p, "rb")
    if f then f:close() return true end
    return false
end

local function touch(p)
    if io == nil then return false end
    local f = io.open(p, "wb")
    if f then f:write("1\n") f:close() return true end
    return false
end

local function find_py()
    local env = os.getenv("ASRDIRECT_PYTHON")
    if env and file_exists(env) then return env end
    local cands = {
        ROOT .. "\\runtime\\pythonw.exe",
        ROOT .. "\\runtime\\Scripts\\pythonw.exe",
        ROOT .. "\\runtime\\python.exe",
        ROOT .. "\\runtime\\Scripts\\python.exe",
    }
    for _, p in ipairs(cands) do
        if file_exists(p) then return p end
    end
    return nil
end
local PY = find_py()

local function find_script(name)
    local dirs = { ROOT .. "\\core", ROOT }
    for _, d in ipairs(dirs) do
        local p = d .. "\\" .. name
        if file_exists(p) then return p end
    end
    return nil
end
local DAEMON_PY = find_script("daemon.py")

local function read_status()
    if io == nil then return nil end
    local f = io.open(STATUS, "r")
    if not f then return nil end
    local st = {}
    for ln in f:lines() do
        local k, v = ln:match("^([%w_]+)=(.*)$")
        if k then
            local n = tonumber(v)
            if n then st[k] = n else st[k] = v end
        end
    end
    f:close()
    if next(st) == nil then return nil end
    return st
end

local function is_live(st)
    if not st then return false end
    if (tonumber(st.running) or 0) ~= 1 then return false end
    local age = os.time() - (tonumber(st.t) or 0)
    local sec = tonumber(st.check_sec) or 10
    return age <= math.max(6, sec * 3)
end

local function write_flag(name, value)
    if io == nil then return false end
    local tmp = STATE .. "\\" .. name .. ".part"
    local dst = STATE .. "\\" .. name
    local f = io.open(tmp, "wb")
    if not f then return false end
    f:write(tostring(value))
    f:close()
    local ok = os.rename(tmp, dst)
    if not ok then
        os.remove(dst)
        ok = os.rename(tmp, dst)
    end
    if not ok then
        os.remove(tmp)
        return false
    end
    return true
end

local function read_file(p)
    if io == nil then return nil end
    local f = io.open(p, "rb")
    if not f then return nil end
    local s = f:read("*a")
    f:close()
    return s
end

local function write_file(p, s)
    if io == nil then return false end
    local f = io.open(p, "wb")
    if not f then return false end
    f:write(s)
    f:close()
    return true
end

local function make_watcher_vbs()
    if not PY or not DAEMON_PY then return nil end
    local tpl = read_file(WATCHER_TPL)
    if not tpl then return nil end
    local s = tpl:gsub("@@ROOT@@", function() return ROOT end)
    s = s:gsub("@@PY@@", function() return PY end)
    s = s:gsub("@@DAEMON@@", function() return DAEMON_PY end)
    return s
end

local function sync_enabled()
    return file_exists(WATCHER)
end

local function get_checked(item)
    if not item then return false end
    local ok, v = pcall(function() return item.Checked end)
    if ok and type(v) == "boolean" then return v end
    if ok and type(v) == "number" then return v ~= 0 end
    local ok2, v2 = pcall(function() return item.CheckState end)
    if ok2 then return v2 == 2 or v2 == true end
    return false
end

local function set_checked(item, val)
    if not item then return false end
    local b = val and true or false
    local done = false
    if pcall(function() item.Checked = b end) then done = true end
    if pcall(function() item.CheckState = b and 2 or 0 end) then done = true end
    return done
end

local lastLog, logAt = nil, 0
local function log_tail()
    local now = os.time()
    if lastLog and now - logAt < 2 then return lastLog end
    logAt = now
    if io == nil then return "（当前脚本环境无法读取日志）" end
    local f = io.open(LOGF, "rb")
    if not f then
        lastLog = "（没有日志文件：" .. LOGF .. "）"
        return lastLog
    end
    local sz = f:seek("end") or 0
    f:seek("set", math.max(0, sz - 8192))
    local s = f:read("*a") or ""
    f:close()
    if sz > 8192 then
        local nl = s:find("\n")
        if nl then s = s:sub(nl + 1) end
    end
    local lines = {}
    for ln in s:gmatch("[^\r\n]+") do lines[#lines + 1] = ln end
    local out = {}
    for i = math.max(1, #lines - 13), #lines do out[#out + 1] = lines[i] end
    lastLog = table.concat(out, "\n")
    return lastLog
end

local function model_text(v)
    local s = tostring(v or "0.6b")
    if s == "1.7b" then return "1.7B" end
    if s == "0.6b" then return "0.6B" end
    return s
end

local function or_dash(st, key)
    if st and st[key] ~= nil and tostring(st[key]) ~= "" then
        return tostring(st[key])
    end
    return "—"
end

local win = disp:AddWindow({
    ID = "AsrDirectUI",
    WindowTitle = "AsrDirect —— 语音转写替换",
    Geometry = { 100, 120, 760, 430 },
    ui:VGroup{
        ID = "Root", Spacing = 8, Margin = 12,

        ui:HGroup{ Weight = 0, Spacing = 8,
            MinimumSize = { 0, 28 }, MaximumSize = { 10000, 28 },
            ui:Label{ ID = "Dot", Text = "●", Weight = 0.04, MinimumSize = { 24, 0 } },
            ui:Label{ ID = "StateLbl", Text = "后台运行中 · 没有需要处理的素材（占位）", Weight = 0.36 },
            ui:Label{ ID = "HintLbl", Text = "直接注入就绪；关闭 Resolve 后自动退出（占位）", Weight = 0.60 },
        },
        ui:HGroup{ Weight = 0, Spacing = 8,
            MinimumSize = { 0, 22 }, MaximumSize = { 10000, 22 },
            ui:Label{ ID = "TimelineLbl", Text = "时间线：未命名时间线（占位）", Weight = 0.45 },
            ui:Label{ ID = "MediaLbl", Text = "素材：未命名素材名称（占位）", Weight = 0.55 },
        },
        ui:HGroup{ Weight = 0, Spacing = 8,
            MinimumSize = { 0, 36 }, MaximumSize = { 10000, 36 },
            ui:Button{ ID = "StartBtn", Text = "启动后台", Weight = 0.15 },
            ui:Button{ ID = "StopBtn", Text = "停止后台", Weight = 0.15 },
            ui:Button{ ID = "CheckBtn", Text = "立即检查", Weight = 0.15 },
            ui:Button{ ID = "ModelBtn", Text = "识别模型：0.6B", Weight = 0.25 },
            ui:CheckBox{ ID = "AutoChk", Text = "随 DaVinci 启停", Weight = 0.30 },
        },
        ui:HGroup{ Weight = 0, Spacing = 8,
            MinimumSize = { 0, 28 }, MaximumSize = { 10000, 28 },
            ui:Button{ ID = "OpenDirBtn", Text = "打开安装目录", Weight = 0.18 },
            ui:Button{ ID = "LogDirBtn", Text = "打开日志目录", Weight = 0.18 },
            ui:Button{ ID = "SyncTrackBtn", Text = "字幕联动：关", Weight = 0.26 },
            ui:Label{ ID = "NoteLbl", Text = "字幕联动：选择把哪条字幕轨绑定到哪条片段轨（默认关，不猜轨道）", Weight = 0.38 },
        },
        ui:TextEdit{ ID = "LogEdit", ReadOnly = true, Weight = 1,
            MinimumSize = { 0, 180 } },
    },
})

local function style_init()
    local map = {
        StartBtn = "primary", StopBtn = "normal", CheckBtn = "normal",
        ModelBtn = "normal", OpenDirBtn = "normal", LogDirBtn = "normal",
        SyncTrackBtn = "normal",
        StateLbl = "value", HintLbl = "hint", TimelineLbl = "value",
        MediaLbl = "value", NoteLbl = "hint", Dot = "primary", LogEdit = "log",
    }
    for id, key in pairs(map) do
        local o = win:Find(id)
        if o then pcall(function() o.StyleSheet = STYLE[key] or STYLE.normal end) end
    end
end

local function sync_track_text(v)
    local s = tostring(v or "")
    if s == "" or s == "off" then return "关" end
    return (s:gsub("=", "↔"))
end

local function set_btn(id, styleKey, enabled)
    local o = win and win:Find(id)
    if not o then return end
    local on = enabled and true or false
    pcall(function() o.Enabled = on end)
    pcall(function()
        o.StyleSheet = on and (STYLE[styleKey] or STYLE.normal) or STYLE.disabled
        if id == "StartBtn" and on then
            o.Text = "启动后台"
        end
    end)
end

local hintMsg, hintAt = "", 0
local function hint(msg, secs)
    hintMsg, hintAt = msg or "", os.time() + (secs or 6)
end

local shownLog = nil
local function refresh()
    local st = read_status()
    local live = is_live(st)
    local dot = win:Find("Dot")
    if dot then pcall(function() dot.Text = live and "●" or "○" end) end
    local sl = win:Find("StateLbl")
    if sl then
        if live then
            pcall(function() sl.Text = "后台运行中 · " .. tostring(st.state or "") end)
        else
            pcall(function() sl.Text = "后台未运行" end)
        end
    end
    local hl = win:Find("HintLbl")
    if hl then
        if hintMsg ~= "" and os.time() <= hintAt then
            pcall(function() hl.Text = hintMsg end)
        elseif live then
            local auto = tonumber(st.auto_exit)
            if auto == 1 then
                pcall(function() hl.Text = "直接注入就绪；关闭 Resolve 后自动退出" end)
            elseif auto == 0 then
                pcall(function() hl.Text = "直接注入就绪；关闭 Resolve 后后台保留" end)
            elseif sync_enabled() then
                pcall(function() hl.Text = "直接注入就绪；随 DaVinci 启停" end)
            else
                pcall(function() hl.Text = "直接注入就绪" end)
            end
        else
            pcall(function() hl.Text = "点「启动后台」按需开启" end)
        end
    end
    local tll = win:Find("TimelineLbl")
    if tll then pcall(function() tll.Text = "时间线：" .. or_dash(st, "timeline") end) end
    local ml = win:Find("MediaLbl")
    if ml then pcall(function() ml.Text = "素材：" .. or_dash(st, "media") end) end
    local mb = win:Find("ModelBtn")
    if mb then
        pcall(function()
            mb.Text = "识别模型：" .. model_text(st and st.asr_model)
        end)
    end
    local sb = win:Find("SyncTrackBtn")
    if sb then
        pcall(function()
            sb.Text = "字幕联动：" .. sync_track_text(st and st.subsync_track)
        end)
    end

    set_btn("StartBtn", "primary", not live)
    set_btn("StopBtn", "normal", live)
    set_btn("CheckBtn", "normal", live)
    local t = log_tail()
    if t ~= shownLog then
        shownLog = t
        local le = win:Find("LogEdit")
        if le then
            local ok = pcall(function() le.PlainText = t end)
            if not ok then pcall(function() le.Text = t end) end
        end
    end
end

function win.On.StartBtn.Clicked(ev)
    if is_live(read_status()) then
        hint("后台已在运行", 6)
        refresh()
        return
    end
    if not PY then
        hint("未找到 Python 运行时：" .. ROOT .. "\\runtime", 12)
        refresh()
        return
    end
    if not DAEMON_PY then
        hint("未找到 daemon.py：" .. ROOT .. "\\core", 12)
        refresh()
        return
    end
    if type(os.execute) ~= "function" then
        hint("当前 Resolve 脚本环境不允许启动进程（os.execute 不可用）", 12)
        refresh()
        return
    end
    if file_exists(STOPF) then os.remove(STOPF) end
    hint("正在启动后台…", 8)
    os.execute('start "" /B "' .. PY .. '" -X utf8 "' .. DAEMON_PY .. '"')
    refresh()
end

function win.On.StopBtn.Clicked(ev)
    if not is_live(read_status()) then
        hint("后台没在运行", 6)
        refresh()
        return
    end
    touch(STOPF)
    hint("已请求停止后台", 8)
    refresh()
end

function win.On.CheckBtn.Clicked(ev)
    if not is_live(read_status()) then
        hint("后台没在运行，先点「启动后台」", 8)
        refresh()
        return
    end
    touch(CHECKF)
    hint("已请求立即检查", 8)
    refresh()
end

function win.On.ModelBtn.Clicked(ev)
    local st = read_status()
    local cur = tostring((st and st.asr_model) or "0.6b")
    local nxt = (cur == "1.7b") and "0.6b" or "1.7b"
    if not write_flag("asr_model.set", nxt) then
        hint("写入模型设置失败（state 目录不可写）", 10)
        refresh()
        return
    end
    hint("识别模型已切换为 " .. model_text(nxt) .. "（数秒内生效）", 10)
    refresh()
end

function win.On.SyncTrackBtn.Clicked(ev)
    if not is_live(read_status()) then
        hint("后台没在运行，先点「启动后台」", 8)
        refresh()
        return
    end
    local st = read_status()
    local opts = {}
    local raw = tostring((st and st.subsync_opts) or "off|ST1=A1|ST1=V1")
    for part in raw:gmatch("[^|]+") do opts[#opts + 1] = part end
    if #opts == 0 then opts = { "off" } end
    local cur = tostring((st and st.subsync_track) or "")
    if cur == "" then cur = "off" end
    local idx = 1
    for i, v in ipairs(opts) do if v == cur then idx = i end end
    local nxt = opts[(idx % #opts) + 1]
    if not write_flag("subsync_track.set", nxt) then
        hint("写入字幕联动设置失败（state 目录不可写）", 10)
        refresh()
        return
    end
    hint("字幕联动已切换为 " .. sync_track_text(nxt) .. "（数秒内生效）", 10)
    refresh()
end

function win.On.AutoChk.Clicked(ev)
    local chk = win:Find("AutoChk")
    if not chk then return end
    pcall(function() os.remove(LEGACY_AUTOSTART) end)
    if get_checked(chk) then
        local wvbs = make_watcher_vbs()
        if not (wvbs and write_file(WATCHER, wvbs)) then
            set_checked(chk, false)
            hint("设置失败：缺少监视器模板或无法写入启动目录", 12)
            refresh()
            return
        end
        if type(os.execute) == "function" then
            os.execute('start "" /B wscript.exe //nologo "' .. WATCHER .. '"')
        end
        hint("已启用随 DaVinci 启停：打开 Resolve 自动启动，关闭后自动退出", 12)
    else
        pcall(function() os.remove(WATCHER) end)
        hint("已关闭随 DaVinci 启停：改为手动启动后台", 10)
    end
    refresh()
end

function win.On.OpenDirBtn.Clicked(ev)
    os.execute('explorer "' .. ROOT .. '"')
end

function win.On.LogDirBtn.Clicked(ev)
    os.execute('explorer "' .. ROOT .. '\\logs"')
end

win.On["AsrDirectUI"].Close = function()
    pcall(function() win:Hide() end)
    pcall(function() disp:ExitLoop() end)
end

local timer = ui.Timer({ ID = "Tick", Interval = 1000, SingleShot = false })
style_init()
pcall(function() os.remove(LEGACY_AUTOSTART) end)   -- 旧「后台常驻」自启已废弃，顺手清理
local ac = win:Find("AutoChk")
if ac then set_checked(ac, sync_enabled()) end
disp.On.Timeout = function(ev)
    if ev.who == "Tick" then refresh() end
end
win:Show()
timer:Start()
refresh()
disp:RunLoop()
timer:Stop()
win:Hide()
