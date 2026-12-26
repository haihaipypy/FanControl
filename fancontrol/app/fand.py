#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
风扇温控守护进程 — 飞牛 fnOS 应用 FanControl 的核心控制逻辑

职责：
  1. 周期性读取 CPU / 硬盘温度
  2. 按分档曲线计算目标转速
  3. 调用 fanctrl 二进制下发转速（仅变化时下发）
  4. 写状态文件供 Web 后端读取

零第三方依赖，仅使用 Python 标准库。
"""

try:
    import fcntl
except ImportError:      # 非 Linux（开发机测试用），锁功能降级
    fcntl = None
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime

# ---------------------------------------------------------------------------
# 路径常量（可由环境变量覆盖，便于测试）
# ---------------------------------------------------------------------------
APPDIR = os.environ.get("FAN_APPDIR", "/var/apps/FanControl/target")
PKGECT = os.environ.get("FAN_PKGETC", "/var/apps/FanControl/etc")
PKGVAR = os.environ.get("FAN_PKGVAR", "/var/apps/FanControl/var")

FANCTRL = os.environ.get("FAN_CTRL_PATH", os.path.join(APPDIR, "bin", "fanctrl"))
# fanctrl 优先用应用自带的；老用户机器上 /root/fanctrl 已存在时作为兜底
FANCTRL_FALLBACK = "/root/fanctrl"

CONFIG_FILE = os.path.join(PKGECT, "config.json")
STATE_FILE = os.path.join(PKGVAR, "state.json")
LOG_FILE = os.path.join(PKGVAR, "fan_control.log")
LOCK_FILE = os.path.join(PKGVAR, "fand.lock")

# sysfs 传感器根目录。抽成常量便于本地测试时注入假目录。
HWMON_BASE = "/sys/class/hwmon"
THERMAL_BASE = "/sys/class/thermal"

# 迟滞 / 渐变 / 紧急直通 —— 三个参数用于消除「边界抖动」和「瞬时尖峰猛冲」
#   hysteresis    : 迟滞温度（℃）。升档需超过当前档上界 + 该值，降档需低于上一档上界 - 该值。
#                   没有它时，空闲温度骑在分界线上会每 30 秒翻一次档（实测日志出现过 15 次/2.5h）。
#   slew_step     : 单次巡检最多变化几档。1 = 逐级走（35→50→70→100），杜绝 35% 直冲 100%。
#   emergency_cpu : CPU 超过该温度时无视迟滞与渐变，直接满速。
#   emergency_hdd : 硬盘超过该温度时同理。
HYSTERESIS_DEFAULT = 3
SLEW_STEP_DEFAULT = 1
EMERGENCY_CPU_DEFAULT = 90
EMERGENCY_HDD_DEFAULT = 70

# 开机全速 —— 系统刚启动时先把风扇拉满吹一遍风道
#   enabled    : 开关
#   seconds    : 持续时间（秒）
#   max_uptime : 仅当系统运行时长 ≤ 该值（秒）时才认为是「刚开机」。
#                这是关键：应用自身重启 / 升级应用后重新拉起守护进程时，
#                系统 uptime 已经很大，不应该再吹一次。默认 600 秒（10 分钟）。
BOOT_BOOST_DEFAULT = {
    "enabled": True,
    "seconds": 60,
    "max_uptime": 600,
}

# 运行时状态（进程内，不落盘；落盘副本在 state.json 里供页面显示）
_BOOST = {"until": 0.0, "start": 0.0, "secs": 0}

# 流量与功耗统计 —— 独立采样线程，与温控决策解耦
#   enabled : 总开关（关掉后停止采集，已有历史保留）
#   interval: 采样间隔（秒），与 check_interval 分开，改温控节奏不影响统计精度
METRICS_DEFAULT = {
    "enabled": True,
    "interval": 30,
    "power": {
        "rate_yuan": 0.6,        # 电价（元 / kWh）
        "price_periods": [],     # 分时电价：[{"start","end","rate"}]
        "tdp_w": 65,             # 估算模型用的 CPU TDP
        "disk_typical_w": 8,     # 机械盘单盘功耗
        "nic_fixed_w": 5,        # 单块活动网卡功耗
        "base_w": 8,             # 主板等固定底座（仅 RAPL 路径叠加）
        "source": "auto",        # auto / ups / rapl / estimate
        "ups": {                 # NUT 读取目标，留空自动探测本机 3493
            "host": "",
            "port": 0,
            "name": "",
        },
    },
    "traffic": {
        "exclude_bridge": True,  # 排除 docker/veth 等虚拟网卡，避免容器流量翻倍
        "containers": True,      # 显示容器流量排行（需要 docker.sock）
    },
}


# 消息推送 —— AutoDocker (/api/push) 与自定义 Webhook 两路并存，共用定时点与告警
#   enabled  : AutoDocker 总开关
#   schedule : 定时点，每项自带要带哪几类内容（功耗 / 流量 / 开关机计划 / 天气）
#   threshold: 转速阈值告警，开机全速期间不判；要连续满 hold_min 分钟才发
#   webhook  : 直连机器人或自建接口，不依赖 AutoDocker
NOTIFY_DEFAULT = {
    "enabled": False,
    "base_url": "",
    "token": "",
    "channels": [],              # 空 = all，交给 AutoDocker 挑已就绪渠道
    "schedule": [],
    "threshold": {"enabled": False, "speed": 100, "hold_min": 5, "cooldown_min": 30},
    "alert": {"enabled": False},   # 气象预警推送
    "webhook": {"enabled": False, "url": "", "type": "feishu", "secret": ""},
}

# 天气预报（晴川观象 qc-meteo，Token 用户自己去官网领取后填在页面上）
WEATHER_DEFAULT = {"enabled": False, "token": "", "city": ""}


# ---------------------------------------------------------------------------
# 默认配置 —— 分档曲线
# 每档: { "cpu": CPU上限, "hdd": 硬盘上限, "speed": 转速% }
# 计算方式：CPU 与硬盘各自从第一档往下找到自己命中的档（`温度 <= 阈值` 即命中），
#           两个结果取"较高转速"（谁热听谁的）。
# 阈值为「该档温度上界」，前档优先。
#
# 默认值按 Intel N150（Tjmax 105℃） + NAS 机械盘（寿命线 40℃，50℃ 起故障率上行）
# 标定，目标：空闲 35% 静音，且不出现边界抖动。
#   CPU  侧实际生效区间： ≤45→25% / 46~60→35% / 61~68→50% / 69~78→70% / ≥79→100%
#   硬盘 侧实际生效区间： ≤45→25% / 46~55→35% / 56~60→50% / 61~66→70% / ≥67→100%
# 叠加迟滞后，35% 档实际会一直保持到 CPU 63℃ / 硬盘 58℃ 才升档。
# CPU 温度余量很大，阈值给得宽；硬盘是寿命短板，61℃ 起就压到 100%。
# ---------------------------------------------------------------------------
DEFAULT_CONFIG = {
    "enabled": True,             # 温控守护总开关
    "check_interval": 30,        # 检测间隔（秒）
    "min_speed": 20,             # 最低转速下限（%）
    "max_speed": 100,            # 最高转速上限（%）
    "curves": [
        {"cpu": 45, "hdd": 45, "speed": 25},
        {"cpu": 60, "hdd": 55, "speed": 35},
        {"cpu": 68, "hdd": 60, "speed": 50},
        {"cpu": 78, "hdd": 66, "speed": 70},
        {"cpu": 999, "hdd": 999, "speed": 100},
    ],
    "hysteresis": HYSTERESIS_DEFAULT,      # 迟滞温度（℃），0 = 关闭
    "slew_step": SLEW_STEP_DEFAULT,        # 单次最多变化档数，0 = 不限制
    "emergency_cpu": EMERGENCY_CPU_DEFAULT,
    "emergency_hdd": EMERGENCY_HDD_DEFAULT,
    "boot_boost": dict(BOOT_BOOST_DEFAULT),  # 开机后先全速转一会儿
    "metrics": json.loads(json.dumps(METRICS_DEFAULT)),  # 流量与功耗统计
    "notify": json.loads(json.dumps(NOTIFY_DEFAULT)),    # 消息推送（AutoDocker）
    "weather": json.loads(json.dumps(WEATHER_DEFAULT)),  # 天气预报（晴川观象）
    "hdd_devices_blacklist": [],  # 排除的块设备名，如 ["sda"]
}


# ---------------------------------------------------------------------------
# 日志
# ---------------------------------------------------------------------------
def log(msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = "[%s] %s" % (ts, msg)
    print(line, flush=True)
    try:
        os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 配置读写
# ---------------------------------------------------------------------------
def _deep_merge(defaults, user):
    """把用户配置叠在默认值上，只合并 dict 层级。

    列表整体替换 —— 定时点、电价时段这种列表必须让用户删得掉，
    用「合并」会导致删掉一条后又被默认值补回来。
    """
    out = json.loads(json.dumps(defaults))
    if not isinstance(user, dict):
        return out
    for k, v in user.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config() -> dict:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))  # deep copy
    if os.path.isfile(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                user = json.load(f)
            if isinstance(user, dict):
                cfg.update(user)
                # 嵌套配置必须深合并，浅合并会让老配置缺新增子项时整段丢掉默认值：
                # 比如升级后 user 里只有 {"enabled": true}，power/traffic 就全没了。
                for key, defaults in (("metrics", METRICS_DEFAULT),
                                      ("notify", NOTIFY_DEFAULT),
                                      ("weather", WEATHER_DEFAULT)):
                    cfg[key] = _deep_merge(defaults, user.get(key))
        except Exception as e:
            log("配置文件解析失败，使用默认配置: %s" % e)
    # 规范化
    cfg["curves"] = sorted(cfg.get("curves") or DEFAULT_CONFIG["curves"],
                           key=lambda c: (c.get("cpu", 999), c.get("hdd", 999)))
    return cfg


def save_default_config_if_missing() -> None:
    try:
        os.makedirs(os.path.dirname(CONFIG_FILE), exist_ok=True)
        if not os.path.isfile(CONFIG_FILE):
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(DEFAULT_CONFIG, f, ensure_ascii=False, indent=2)
            log("已生成默认配置文件: %s" % CONFIG_FILE)
    except Exception as e:
        log("写入默认配置失败: %s" % e)


# ---------------------------------------------------------------------------
# 状态读写
# ---------------------------------------------------------------------------
def read_state() -> dict:
    if os.path.isfile(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def write_state(**kwargs) -> None:
    st = read_state()
    st.update(kwargs)
    st["updated_at"] = time.time()
    try:
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, indent=2)
        os.replace(tmp, STATE_FILE)
    except Exception as e:
        log("写状态文件失败: %s" % e)


# ---------------------------------------------------------------------------
# 温度读取
#
# ⚠️ 传感器选择是这套方案最容易出错的地方：**读到了值 ≠ 读对了传感器**。
# 实测踩过的坑（拾光坞 G2）：
#   1) /sys/class/thermal/thermal_zone0 是 acpitz（ACPI 热区），
#      常年给一个恒定假值（如永远 27℃），绝不能当 CPU 温度用。
#   2) 按 tempN_input 的**序号**挑传感器不可靠 —— 不同主板/内核下顺序不一样。
#      必须按 tempN_label 匹配（coretemp 的 "Package id 0"、k10temp 的 "Tctl"）。
#   3) 硬盘温度优先走 hwmon 的 drivetemp（内核直读，**不唤醒休眠盘**），
#      smartctl 只作兜底。
# 因此：hwmon 提为首选，acpitz 明确排除，并记录实际取值来源供页面显示。
# ---------------------------------------------------------------------------

# CPU 相关的 hwmon 芯片名（小写匹配）
CPU_HWMON_CHIPS = (
    "coretemp",      # Intel
    "k10temp",       # AMD
    "zenpower",      # AMD（第三方驱动）
    "x86_pkg_temp",  # Intel 包温（部分内核）
    "cpu_thermal",   # ARM SoC
    "cpu-thermal",
)

# CPU label 偏好（按顺序匹配，越靠前越优先）
CPU_LABEL_PREFER = (
    "package id 0",  # Intel 整包温度
    "tctl",          # AMD 控制温度
    "tdie",          # AMD 核心温度
    "package",
    "cpu",
)


def _read_millideg(path):
    """读 sysfs 毫摄氏度文件，返回整数摄氏度；无效返回 None"""
    try:
        with open(path, "r") as f:
            raw = f.read().strip()
        if not raw:
            return None
        t = int(raw) // 1000
        if 0 < t < 150:
            return t
    except Exception:
        pass
    return None


def _hwmon_chips():
    """枚举 /sys/class/hwmon，返回 [(目录, 原始chip名, 小写chip名)]"""
    out = []
    base = HWMON_BASE
    try:
        entries = sorted(os.listdir(base))
    except Exception:
        return out
    for name in entries:
        d = os.path.join(base, name)
        try:
            with open(os.path.join(d, "name"), "r") as f:
                chip = f.read().strip()
        except Exception:
            continue
        out.append((d, chip, chip.lower()))
    return out


def _block_name_from_device(devlink):
    """由 hwmon 的 device 软链反查块设备名（sda / nvme0n1 ...）"""
    try:
        real = os.path.realpath(devlink)
    except Exception:
        return None
    if not real or not os.path.exists(real):
        return None
    parts = [p for p in real.split(os.sep) if p]
    if "block" in parts:
        i = parts.index("block")
        if i + 1 < len(parts):
            return parts[i + 1]
    return os.path.basename(real) or None


def read_cpu_temp():
    """返回 (温度 or None, 来源说明)

    优先级：
      1. hwmon 的 coretemp / k10temp 等 —— **按 tempN_label 挑，不按序号**
      2. /sys/class/thermal/thermal_zone* —— **跳过 acpitz**（ACPI 假值）
      3. sensors 命令 —— 最后兜底
    """
    # 1) hwmon 优先
    for d, chip, chip_l in _hwmon_chips():
        if not any(k in chip_l for k in CPU_HWMON_CHIPS):
            continue
        items = []  # [(label, idx, value)]
        try:
            files = os.listdir(d)
        except Exception:
            continue
        for fn in files:
            m = re.match(r"temp(\d+)_input$", fn)
            if not m:
                continue
            idx = m.group(1)
            val = _read_millideg(os.path.join(d, fn))
            if val is None:
                continue
            label = ""
            try:
                with open(os.path.join(d, "temp%s_label" % idx), "r") as f:
                    label = f.read().strip()
            except Exception:
                pass
            items.append((label, idx, val))
        if not items:
            continue
        # 按 label 偏好挑
        for kw in CPU_LABEL_PREFER:
            for label, idx, val in items:
                if kw in label.lower():
                    return val, "hwmon:%s temp%s(%s)" % (chip, idx, label)
        # label 都识别不出来 -> 取所有传感器最大值（比盲选序号安全）
        label, idx, val = max(items, key=lambda x: x[2])
        return val, "hwmon:%s temp%s(无label,取最大)" % (chip, idx)

    # 2) thermal_zone（明确排除 acpitz）
    tbase = THERMAL_BASE
    try:
        zones = sorted(os.listdir(tbase))
    except Exception:
        zones = []
    for z in zones:
        if not z.startswith("thermal_zone"):
            continue
        zdir = os.path.join(tbase, z)
        try:
            with open(os.path.join(zdir, "type"), "r") as f:
                ztype = f.read().strip()
        except Exception:
            ztype = ""
        if "acpitz" in ztype.lower():
            continue          # ACPI 热区常年恒定的假值，直接跳过
        val = _read_millideg(os.path.join(zdir, "temp"))
        if val is not None:
            return val, "thermal:%s(%s)" % (z, ztype or "?")

    # 3) sensors 兜底
    try:
        out = subprocess.run(["sensors"], capture_output=True, text=True,
                             timeout=10).stdout
        temps = [int(x) for x in re.findall(r"\+(\d+)\.\d+°C", out)]
        if temps:
            return max(temps), "sensors(取最大)"
    except Exception:
        pass
    return None, "未找到可用传感器"


def get_cpu_temp():
    """兼容旧调用的简版：只返回温度"""
    return read_cpu_temp()[0]


def _list_disks(blacklist):
    disks = []
    try:
        out = subprocess.run(["lsblk", "-dn", "-o", "NAME,TYPE"],
                             capture_output=True, text=True, timeout=10).stdout
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1] == "disk":
                name = parts[0]
                if name.startswith(("loop", "zram", "sr")):
                    continue
                if name in blacklist:
                    continue
                disks.append(name)
    except Exception as e:
        log("lsblk 执行失败: %s" % e)
    return disks


def _disk_sleeping(dev):
    """判断硬盘是否休眠，避免唤醒"""
    try:
        r = subprocess.run(["hdparm", "-C", dev], capture_output=True,
                           text=True, timeout=10)
        txt = (r.stdout or "").lower()
        if "standby" in txt or "sleeping" in txt:
            return True
    except Exception:
        pass
    return False


def _smart_temp(dev):
    """smartctl 读温度。优先精确匹配 ATA 属性 194 / NVMe Temperature 行。

    别用「任意含 temperature 的行 + 取最后一个数字」这种模糊匹配 ——
    有些盘的 SMART 表里同时有 190 Airflow_Temperature_Cel 和 194 Temperature_Celsius，
    模糊匹配可能取到前者（机箱进风温度，不是盘温）。
    """
    try:
        r = subprocess.run(["smartctl", "-A", "-n", "standby", dev],
                           capture_output=True, text=True, timeout=15)
        out = r.stdout or ""
    except Exception:
        return None

    # ATA：194 Temperature_Celsius
    for line in out.splitlines():
        if re.match(r"^\s*194\s", line) and "temperature" in line.lower():
            nums = re.findall(r"(\d+)", line)
            if nums:
                val = int(nums[-1])
                if 0 < val < 100:
                    return val
    # NVMe：Temperature:  40 Celsius
    m = re.search(r"^\s*Temperature:\s+(\d+)\s+Celsius", out, re.M)
    if m:
        val = int(m.group(1))
        if 0 < val < 100:
            return val
    # 兜底：任意含 temperature 的行取最后一个数字
    for line in out.splitlines():
        if "temperature" in line.lower():
            nums = re.findall(r"(\d+)", line)
            if nums:
                val = int(nums[-1])
                if 0 < val < 100:
                    return val
    return None


def read_hdd_temp(blacklist=None):
    """返回 (温度 or None, 来源说明)

    优先级：
      1. hwmon 的 drivetemp —— 内核直读，**不唤醒休眠中的盘**
      2. smartctl -A -n standby —— 兜底
    多盘时取最高温（最保守）。
    """
    blacklist = blacklist or []
    best = None
    best_name = None

    # 1) hwmon drivetemp
    for d, chip, chip_l in _hwmon_chips():
        if "drivetemp" not in chip_l:
            continue
        name = _block_name_from_device(os.path.join(d, "device"))
        if name and name in blacklist:
            continue
        val = _read_millideg(os.path.join(d, "temp1_input"))
        if val is not None and (best is None or val > best):
            best = val
            best_name = name or chip
    if best is not None:
        return best, "drivetemp:%s" % best_name

    # 2) smartctl 兜底
    for name in _list_disks(blacklist):
        dev = "/dev/" + name
        if _disk_sleeping(dev):
            continue
        t = _smart_temp(dev)
        if t is not None and (best is None or t > best):
            best = t
            best_name = name
    if best is not None:
        return best, "smartctl:%s" % best_name
    return None, "无有效数据"


def get_hdd_temp(blacklist=None):
    """兼容旧调用的简版：只返回温度"""
    return read_hdd_temp(blacklist)[0]


# ---------------------------------------------------------------------------
# 风扇控制
# ---------------------------------------------------------------------------
def resolve_fanctrl():
    if os.path.isfile(FANCTRL) and os.access(FANCTRL, os.X_OK):
        return FANCTRL
    if os.path.isfile(FANCTRL_FALLBACK) and os.access(FANCTRL_FALLBACK, os.X_OK):
        return FANCTRL_FALLBACK
    return None


def set_fan_speed(speed: int):
    """下发转速，返回 (成功布尔, 错误信息)"""
    binary = resolve_fanctrl()
    if not binary:
        return False, "未找到 fanctrl 可执行文件"
    speed = max(0, min(100, int(speed)))
    try:
        r = subprocess.run([binary, str(speed)], capture_output=True,
                           text=True, timeout=15)
        if r.returncode == 0:
            return True, None
        return False, "fanctrl 退出码 %d: %s" % (r.returncode, (r.stderr or "").strip())
    except Exception as e:
        return False, str(e)


# ---------------------------------------------------------------------------
# 开机全速
#
# 为什么要做：整机刚上电时，BIOS 交接完风扇默认档偏低，而系统启动这几分钟
#   CPU 正在跑一堆服务（飞牛的 docker / 相册索引 / 应用中心扫描），是最热的一段。
#   先满速吹 1 分钟，把机箱里积的热和开机瞬间的积热排掉，再交回曲线，
#   比「让曲线慢慢升档」更稳，也顺手把滤网/风道的灰吹一遍。
#
# 为什么用 /proc/uptime 判定，而不是「进程一启动就吹」：
#   升级应用、改配置重启服务、手动重启守护进程，都会让本进程重新启动。
#   如果只看进程启动，这些场景都会触发一次满速 —— 用户会觉得莫名其妙。
#   uptime 大 = 系统早就在跑 = 这不是「开机」，跳过。
# ---------------------------------------------------------------------------
def read_uptime():
    """/proc/uptime 第一列 = 系统已运行秒数。读不到返回 None。"""
    try:
        with open("/proc/uptime", "r") as f:
            return float(f.read().split()[0])
    except Exception:
        return None


def _boot_boost_conf(cfg: dict):
    """规整 boot_boost 配置，返回 (enabled, seconds, max_uptime)"""
    bb = cfg.get("boot_boost")
    if not isinstance(bb, dict):
        bb = BOOT_BOOST_DEFAULT
    enabled = bool(bb.get("enabled", True))
    secs = _int_or(bb.get("seconds"), BOOT_BOOST_DEFAULT["seconds"])
    secs = max(0, min(3600, secs))
    max_up = _int_or(bb.get("max_uptime"), BOOT_BOOST_DEFAULT["max_uptime"])
    max_up = max(60, min(86400, max_up))
    return enabled, secs, max_up


def boot_boost_launch(cfg: dict) -> None:
    """进程启动时调用：判定要不要进入开机全速，并立刻把风扇拉满。"""
    _BOOST["until"] = 0.0
    _BOOST["start"] = 0.0
    _BOOST["secs"] = 0

    enabled, secs, max_up = _boot_boost_conf(cfg)
    if not enabled:
        log("[boot] 开机全速：已关闭")
        return
    if secs <= 0:
        log("[boot] 开机全速：时长 0 秒，跳过")
        return

    up = read_uptime()
    if up is None:
        log("[boot] 开机全速：读不到 /proc/uptime，跳过")
        return
    if up > max_up:
        log("[boot] 开机全速：系统已运行 %.0f 秒（>%d 秒），判定为应用重启而非开机，跳过"
            % (up, max_up))
        return

    speed = max(0, min(100, _int_or(cfg.get("max_speed"), 100)))
    ok, err = set_fan_speed(speed)
    if not ok:
        log("[boot] 开机全速：设置 %d%% 失败: %s" % (speed, err))
        return

    now = time.time()
    _BOOST["start"] = now
    _BOOST["until"] = now + secs
    _BOOST["secs"] = secs
    log("[boot] 开机全速：风扇拉到 %d%%，持续 %d 秒（系统运行 %.0f 秒）"
        % (speed, secs, up))
    write_state(current_speed=speed, target_speed=speed, last_action="开机全速",
                boot_boost_active=True, boost_until=_BOOST["until"])


def boot_boost_active() -> bool:
    return _BOOST["until"] > time.time()


# ---------------------------------------------------------------------------
# 曲线计算
# ---------------------------------------------------------------------------
def _int_or(value, default):
    """配置项可能是 None / 字符串 / 空值，统一转成 int"""
    try:
        if value is None or value == "":
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def _speed_for(value, key, cfg, fallback):
    """单侧查表（无迟滞版，保留给测试与兼容）：返回该侧需要的转速"""
    if value is None:
        return None
    for tier in cfg["curves"]:
        if value <= tier.get(key, 999):
            return tier.get("speed", fallback)
    return cfg.get("max_speed", fallback)


def _naive_tier(temp, key, tiers):
    """不带迟滞的档位索引"""
    for i, tier in enumerate(tiers):
        if temp <= tier.get(key, 999):
            return i
    return len(tiers) - 1


def _tier_index(temp, key, tiers, cur_idx, hyst):
    """带迟滞的档位索引 —— 消除「温度骑在分界线上反复翻档」

    规则（以 CPU 档位 45/60/68/78/999、迟滞 3℃ 为例）：
      · 当前在第 2 档（上界 60）时，温度要 **>63℃** 才会升到第 3 档；
      · 当前在第 3 档（上一档上界 60）时，温度要 **<57℃** 才会降回第 2 档。
    中间 57~63℃ 是死区，保持现状 —— 这正是消灭抖动的关键。
    """
    if temp is None:
        return None
    n = len(tiers)
    if cur_idx is None or not (0 <= cur_idx < n):
        return _naive_tier(temp, key, tiers)
    i = cur_idx
    while i + 1 < n and temp > tiers[i].get(key, 999) + hyst:
        i += 1
    while i > 0 and temp < tiers[i - 1].get(key, 999) - hyst:
        i -= 1
    return i


def _clamp_step(cur, new, step):
    """渐变限速：单次最多变化 step 档"""
    if cur is None or new is None or step <= 0:
        return new
    if new > cur + step:
        return cur + step
    if new < cur - step:
        return cur - step
    return new


def calc_target_speed(cfg: dict, cpu_temp, hdd_temp) -> int:
    """无迟滞的静态查表版（兼容旧调用）

    CPU 与硬盘分别查表，取两者中更高的转速需求（谁热听谁的）。
    """
    speeds = []
    cpu_speed = _speed_for(cpu_temp, "cpu", cfg, 100)
    hdd_speed = _speed_for(hdd_temp, "hdd", cfg, 100)
    if cpu_speed is not None:
        speeds.append(cpu_speed)
    if hdd_speed is not None:
        speeds.append(hdd_speed)
    if not speeds:
        return cfg.get("max_speed", 100)
    target = max(speeds)
    return max(cfg.get("min_speed", 0), min(cfg.get("max_speed", 100), target))


def decide_speed(cfg: dict, cpu_temp, hdd_temp, cpu_idx=None, hdd_idx=None):
    """带迟滞 + 渐变 + 紧急直通的决策函数

    返回 (目标转速, CPU 档位, 硬盘档位)。

    cpu_idx / hdd_idx 是上一次决策留下的档位（存在 state.json 里），
    迟滞和渐变都必须依赖它 —— 只看单次温度是做不到的。
    """
    tiers = cfg.get("curves") or DEFAULT_CONFIG["curves"]
    n = len(tiers)
    hyst = _int_or(cfg.get("hysteresis"), HYSTERESIS_DEFAULT)
    step = _int_or(cfg.get("slew_step"), SLEW_STEP_DEFAULT)
    emerg_cpu = _int_or(cfg.get("emergency_cpu"), EMERGENCY_CPU_DEFAULT)
    emerg_hdd = _int_or(cfg.get("emergency_hdd"), EMERGENCY_HDD_DEFAULT)

    cpu_i = _tier_index(cpu_temp, "cpu", tiers, cpu_idx, hyst)
    hdd_i = _tier_index(hdd_temp, "hdd", tiers, hdd_idx, hyst)

    # 上一次的档位可能因为用户改过曲线而越界，先做合法性检查
    cpu_prev = cpu_idx if isinstance(cpu_idx, int) and 0 <= cpu_idx < n else None
    hdd_prev = hdd_idx if isinstance(hdd_idx, int) and 0 <= hdd_idx < n else None

    # 紧急直通：真过热时无视迟滞与渐变，立刻满速
    emergency = False
    if cpu_temp is not None and cpu_temp >= emerg_cpu:
        cpu_i = n - 1
        emergency = True
    if hdd_temp is not None and hdd_temp >= emerg_hdd:
        hdd_i = n - 1
        emergency = True

    if not emergency:
        cpu_i = _clamp_step(cpu_prev, cpu_i, step)
        hdd_i = _clamp_step(hdd_prev, hdd_i, step)

    # 落库前把档位索引收敛到合法范围
    if cpu_i is not None:
        cpu_i = max(0, min(n - 1, cpu_i))
    if hdd_i is not None:
        hdd_i = max(0, min(n - 1, hdd_i))

    speeds = []
    for i in (cpu_i, hdd_i):
        if i is not None:
            speeds.append(tiers[i].get("speed", cfg.get("max_speed", 100)))
    if not speeds:
        return cfg.get("max_speed", 100), cpu_i, hdd_i
    target = max(speeds)
    lo = _int_or(cfg.get("min_speed"), 0)
    hi = _int_or(cfg.get("max_speed"), 100)
    return max(lo, min(hi, target)), cpu_i, hdd_i


# ---------------------------------------------------------------------------
# 单次巡检
# ---------------------------------------------------------------------------
def tick(cfg: dict) -> None:
    cpu, cpu_src = read_cpu_temp()
    hdd, hdd_src = read_hdd_temp(cfg.get("hdd_devices_blacklist"))

    st = read_state()
    current = st.get("current_speed")

    # --- 开机全速期间：只采集温度，转速锁死，不参与曲线决策 -----------------
    if _BOOST["until"] > 0:
        now = time.time()
        speed = max(0, min(100, _int_or(cfg.get("max_speed"), 100)))
        # 用户在全速期间自己动了滑块 → 尊重手动，立刻结束全速。
        # 判据必须带时间：state 里的 manual 标志是「曾经手动过」的残留，
        # 只有 last_change 落在全速开始之后才算「这次是全速期间手动」。
        if st.get("manual") and (st.get("last_change") or 0) >= _BOOST["start"]:
            log("[boot] 检测到手动调速，提前结束开机全速")
            _BOOST["until"] = 0
            # 本轮直接返回，别按曲线把用户刚调的值又压回去
            write_state(boot_boost_active=False, cpu_temp=cpu, hdd_temp=hdd,
                        cpu_source=cpu_src, hdd_source=hdd_src)
            return
        elif now < _BOOST["until"]:
            if current != speed:
                ok, err = set_fan_speed(speed)
                if not ok:
                    log("[boot] 全速期间设置 %d%% 失败: %s" % (speed, err))
            log("[boot] 开机全速中，剩余 %d 秒（CPU:%s°C HDD:%s°C）"
                % (int(round(_BOOST["until"] - now)),
                   cpu if cpu is not None else "未知",
                   hdd if hdd is not None else "未知"))
            # 刻意不写 last_change / manual：那会让上面的「手动判定」误触发
            write_state(cpu_temp=cpu, hdd_temp=hdd, target_speed=speed,
                        cpu_source=cpu_src, hdd_source=hdd_src,
                        boot_boost_active=True, boost_until=_BOOST["until"])
            return
        else:
            log("[boot] 开机全速结束（%d 秒），交回温控曲线" % _BOOST["secs"])
            _BOOST["until"] = 0
            write_state(boot_boost_active=False)
    # ---------------------------------------------------------------------

    if cpu is None and hdd is None:
        log("无法获取任何温度数据，跳过本次调整 (CPU源:%s / HDD源:%s)"
            % (cpu_src, hdd_src))
        write_state(cpu_temp=cpu, hdd_temp=hdd, last_error="温度读取失败",
                    cpu_source=cpu_src, hdd_source=hdd_src)
        return

    # 带上一次档位做迟滞/渐变决策（只看单次温度做不到）
    target, cpu_i, hdd_i = decide_speed(
        cfg, cpu, hdd, st.get("cpu_tier"), st.get("hdd_tier"))

    if current != target:
        ok, err = set_fan_speed(target)
        if ok:
            log("转速调整: %s%% -> %s%% (CPU:%s°C HDD:%s°C)"
                % (current, target, cpu if cpu is not None else "未知",
                   hdd if hdd is not None else "未知"))
            write_state(current_speed=target, last_action="温控曲线调整",
                        last_change=time.time(), last_error=None)
        else:
            log("设置转速 %s%% 失败: %s" % (target, err))
            write_state(last_error=err)
    else:
        log("CPU:%s°C HDD:%s°C 转速:%s%% (无需调整)"
            % (cpu if cpu is not None else "未知",
               hdd if hdd is not None else "未知", current))

    write_state(cpu_temp=cpu, hdd_temp=hdd, target_speed=target,
                cpu_source=cpu_src, hdd_source=hdd_src,
                cpu_tier=cpu_i, hdd_tier=hdd_i)


# ---------------------------------------------------------------------------
# 定时开关机调度线程
#
# 为什么不单独起一个进程？
#   本进程（fand.py）已经是 root 常驻，且被 systemd 自启服务拉起。
#   把调度放在这里的后台线程，无人值守开机后调度器一定在跑；
#   单独进程还要多一套 pidfile / 启停 / 互斥，收益为零。
#
# 为什么固定 15 秒而不是跟着 check_interval 走？
#   用户可以把检测间隔调到 300 秒，那样会整分钟整分钟地漏掉计划。
#   两个循环的节拍必须解耦。
# ---------------------------------------------------------------------------
def _power_loop():
    try:
        import powersched
    except Exception as e:
        log("定时开关机模块加载失败: %s" % e)
        return

    log("定时开关机调度已启动（%s）" % powersched.describe())
    last_logged_day = None
    while True:
        try:
            powersched.tick()
            # RTC 对齐每 5 分钟做一次即可，没必要每一轮都读 sysfs
            if time.time() - _power_loop.last_sync >= 300:
                powersched.sync_rtc()
                _power_loop.last_sync = time.time()
                # 每天打一次闹钟状态，方便排查「为什么没自动开机」
                today = datetime.now().strftime("%Y-%m-%d")
                if today != last_logged_day:
                    r = powersched.rtc_info()
                    if r["alarm"]:
                        log("RTC 闹钟当前指向 %s（%s）"
                            % (datetime.fromtimestamp(r["alarm"]).strftime("%m-%d %H:%M"),
                               r["offset_text"]))
                    elif r["supported"]:
                        log("RTC 闹钟未设置（没有开机计划，或计划已到期）")
                    else:
                        log("RTC 唤醒不可用: %s" % r["error"])
                    last_logged_day = today
        except Exception as e:
            log("定时开关机调度异常: %s" % e)
        time.sleep(15)


_power_loop.last_sync = 0.0


# ---------------------------------------------------------------------------
# 流量与功耗统计线程
#
# 为什么不挂在 tick() 里？
#   tick 会因为「开机全速」「温控暂停」「温度读不到」提前 return，
#   把采样挂在那里必然漏数据。统计是独立职责，跟温控决策无关。
#
# 为什么不用 check_interval 的节拍？
#   用户可能把温控间隔调到 300 秒，那样流量/功耗采样就太稀了。
#   两个循环的节拍必须解耦。
#
# 为什么每轮重读配置？
#   页面上的开关、电价改完要立刻生效，而本线程拿到的 cfg 是启动时的快照。
# ---------------------------------------------------------------------------
def _metrics_loop():
    start_logged = False
    err_logged_ts = 0.0
    while True:
        try:
            cfg = load_config()
            m = cfg.get("metrics") or {}
            try:
                interval = max(10, min(600, int(m.get("interval") or 30)))
            except (TypeError, ValueError):
                interval = 30

            if not m.get("enabled", True):
                time.sleep(max(interval, 30))
                continue

            if not start_logged:
                start_logged = True
                try:
                    import energy
                    src = "RAPL 实测" if energy.rapl_domains() else "模型估算（无 RAPL）"
                except Exception:
                    src = "未知"
                log("流量与功耗统计已启动（每 %d 秒采样一次，功耗来源：%s）"
                    % (interval, src))

            for mod, label in (("energy", "功耗"), ("netflow", "流量")):
                try:
                    __import__(mod).sample(cfg)
                except Exception as e:
                    # 限频：一个坏掉的读数不该把日志刷满
                    if time.time() - err_logged_ts > 300:
                        err_logged_ts = time.time()
                        log("%s采样失败: %s" % (label, e))

            time.sleep(interval)
        except Exception as e:
            log("统计线程异常: %s" % e)
            time.sleep(30)


# ---------------------------------------------------------------------------
# 消息推送
# ---------------------------------------------------------------------------
def _notify_loop():
    """每 20 秒看一次：有没有到点的定时推送、转速有没有踩到阈值。

    20 秒是有意的：定时点按「分钟」匹配，循环必须比一分钟密，否则边界上
    会整分钟漏过去。代价只是每轮读一次配置和一个状态文件，可以忽略。
    """
    started = False
    err_ts = 0.0
    while True:
        try:
            cfg = load_config()
            n = cfg.get("notify") or {}
            wh = (n.get("webhook") or {})
            if not (n.get("enabled") or wh.get("enabled")):
                time.sleep(60)
                continue

            import notify
            if not started:
                started = True
                c = notify.conf(cfg)
                ways = []
                if c["enabled"]:
                    ways.append("AutoDocker(%s，渠道 %s)" % (
                        c["base_url"] or "未填地址",
                        "、".join(notify.CHANNEL_TEXT[x] for x in c["channels"]) or "全部已就绪"))
                if c["webhook"]["enabled"]:
                    ways.append("Webhook(%s，%s)" % (
                        c["webhook"]["url"] or "未填地址",
                        notify.WEBHOOK_TYPE_TEXT.get(c["webhook"]["type"], c["webhook"]["type"])))
                log("消息推送已启动（%s，定时点 %d 个，阈值 %s）"
                    % (" + ".join(ways), len(c["schedule"]),
                       ("%d%% / 连续 %d 分钟 / 冷却 %d 分钟"
                        % (c["threshold"]["speed"], c["threshold"]["hold_min"],
                           c["threshold"]["cooldown_min"]))
                       if c["threshold"]["enabled"] else "关闭"))

            fired = notify.tick(cfg, read_state())
            for f in fired:
                kind = {"schedule": "定时", "threshold": "阈值", "alert": "天气预警"}.get(f.get("kind"), "推送")
                log("[notify] %s 推送成功：%s（%s）"
                    % (kind, f["title"],
                       "、".join(x.get("channel", "") for x in f.get("sent") or []) or "无回执")
                    if f["ok"] else
                    "[notify] %s 推送失败：%s —— %s"
                    % (kind, f["title"], f["error"]))
            time.sleep(20)
        except Exception as e:
            # 推送只是附带功能，出任何问题都不能把守护进程带走
            if time.time() - err_ts > 300:
                err_ts = time.time()
                log("消息推送线程异常: %s" % e)
            time.sleep(30)


# ---------------------------------------------------------------------------
# 天气预报（晴川观象）
# ---------------------------------------------------------------------------
def _weather_loop():
    """天气 / 预警刷新：每 30 秒看一眼是否过了 10 分钟 TTL，到点才真请求。

    只负责把数据写进 weather_cache.json；页面和推送线程都读那份缓存，
    这样接口慢或挂了也不会卡住别的循环。
    """
    last_note = ""
    while True:
        try:
            cfg = load_config()
            w = cfg.get("weather") or {}
            if w.get("enabled") and w.get("token") and w.get("city"):
                import weather
                cache = weather.refresh_if_due(cfg) or {}
                note = "%s|%s" % (cache.get("state"), cache.get("error") or "")
                if note != last_note:
                    last_note = note
                    if cache.get("ok"):
                        log("天气预报已更新：%s（%d 天预报，%d 条生效预警）"
                            % (cache.get("location") or w.get("city"),
                               len(cache.get("daily") or []),
                               len(cache.get("warnings") or [])))
                    else:
                        log("天气预报获取失败：%s" % (cache.get("error") or cache.get("state") or "未知原因"))
            else:
                last_note = ""
            time.sleep(30)
        except Exception as e:
            log("天气线程异常（已忽略）：%s" % e)
            time.sleep(60)


# ---------------------------------------------------------------------------
# 主循环
# ---------------------------------------------------------------------------
def acquire_lock():
    """获取单例文件锁。已有实例在跑时返回 None，调用方应直接退出。

    作用：应用可能被多处拉起（systemd 服务 + 应用的 cmd/main），
    没有互斥会导致两个守护进程同时调 fanctrl、同时写日志。
    """
    try:
        os.makedirs(os.path.dirname(LOCK_FILE), exist_ok=True)
        fh = open(LOCK_FILE, "w")
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fh.write(str(os.getpid()))
        fh.flush()
        return fh  # 持有引用，进程存活期间不释放
    except (IOError, OSError):
        return None


def main():
    # 单例保护：拿不到锁说明已有实例在跑，直接退出
    lock = acquire_lock()
    if lock is None:
        print("已有 fand 实例在运行，本次启动退出", flush=True)
        return

    log("=" * 50)
    log("风扇温控守护进程启动 (pid=%d)" % os.getpid())
    log("APPDIR=%s" % APPDIR)
    log("fanctrl=%s" % (resolve_fanctrl() or "未找到"))

    save_default_config_if_missing()

    # 首次启动：把转速拉到曲线基准（最低档转速），避免停留在 BIOS 默认
    cfg = load_config()

    # 启动时探测一次传感器来源，写进日志 —— 排查「读到的值不对」时第一眼就看这里
    _ct, _cs = read_cpu_temp()
    _ht, _hs = read_hdd_temp(cfg.get("hdd_devices_blacklist"))
    log("温度传感器: CPU=%s -> %s | HDD=%s -> %s"
        % (_cs, ("%s°C" % _ct) if _ct is not None else "读取失败",
           _hs, ("%s°C" % _ht) if _ht is not None else "读取失败"))
    log("平滑策略: 迟滞 %s℃ | 单次最多 %s 档 | 紧急直通 CPU≥%s℃ / HDD≥%s℃"
        % (cfg.get("hysteresis"), cfg.get("slew_step"),
           cfg.get("emergency_cpu"), cfg.get("emergency_hdd")))
    _bb_en, _bb_sec, _bb_up = _boot_boost_conf(cfg)
    log("开机全速: %s（%d 秒，系统运行 ≤%d 秒时才触发）"
        % ("开启" if _bb_en else "关闭", _bb_sec, _bb_up))

    # 定时开关机调度（后台线程，跟着本进程一起起落）
    threading.Thread(target=_power_loop, name="power-sched", daemon=True).start()

    # 流量与功耗统计（后台线程，节拍与温控解耦）
    threading.Thread(target=_metrics_loop, name="metrics", daemon=True).start()
    threading.Thread(target=_notify_loop, name="notify", daemon=True).start()
    threading.Thread(target=_weather_loop, name="weather", daemon=True).start()

    st = read_state()
    if st.get("current_speed") is None:
        base = cfg["curves"][0].get("speed", 30) if cfg["curves"] else 30
        ok, err = set_fan_speed(base)
        if ok:
            log("初始化转速为 %s%%" % base)
            write_state(current_speed=base, last_action="初始化")
        else:
            log("初始化转速失败: %s" % err)

    # 放在初始化之后：初始化可能把转速设成低档，全速要覆盖它
    boot_boost_launch(cfg)

    last_cfg_mtime = 0
    while True:
        try:
            # 每次循环重新读配置，实现页面改参数即时生效
            try:
                mtime = os.path.getmtime(CONFIG_FILE)
            except OSError:
                mtime = 0
            if mtime != last_cfg_mtime:
                cfg = load_config()
                last_cfg_mtime = mtime

            if cfg.get("enabled", True):
                tick(cfg)
            else:
                log("温控已暂停（页面关闭了守护开关）")
                write_state(paused=True)

            interval = max(5, int(cfg.get("check_interval", 30)))
            # 全速期间缩短轮询，否则 check_interval=30 会把「60 秒」拖成 60~90 秒
            if _BOOST["until"] > 0:
                left = _BOOST["until"] - time.time()
                interval = max(2, min(interval, int(left) + 1))
            time.sleep(interval)
        except KeyboardInterrupt:
            log("收到中断信号，退出")
            break
        except Exception as e:
            log("主循环异常: %s" % e)
            time.sleep(10)


if __name__ == "__main__":
    main()
