#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""消息推送 —— 把 G2飞牛助手的统计与告警推出去。

支持两路并存，共用同一份定时点、阈值告警与天气预警：

1. **AutoDocker**（v1.7.0 起）：只存一个令牌，飞书 / Telegram / 钉钉 / 企业微信
   的凭据全在 AutoDocker 那边。`channel` 只接受单个值，多选拆成多次请求。
2. **Webhook**（v2.0.0 起）：直接 POST 到用户自己的机器人或自建接口，不依赖
   AutoDocker。支持飞书、钉钉、企业微信自定义机器人（含飞书/钉钉加签），
   以及通用 JSON / 纯文本两种自建服务格式。

定时点用「日期 + 时间」做去重键并落盘，进程重启、应用升级都不会把当天
已经发过的点再补一遍 —— 重复推送比漏发更让人烦。

零第三方依赖，只用标准库。
"""
import base64
import hashlib
import hmac
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

PKGVAR = os.environ.get("FAN_PKGVAR", "/var/apps/FanControl/var")
STATE_FILE = os.path.join(PKGVAR, "notify_state.json")

CHANNELS = ("feishu", "telegram", "dingtalk", "wecom")
CHANNEL_TEXT = {"all": "全部渠道", "feishu": "飞书", "telegram": "Telegram",
                "dingtalk": "钉钉", "wecom": "企业微信"}
WEBHOOK_TYPES = ("feishu", "dingtalk", "wecom", "json", "text")
WEBHOOK_TYPE_TEXT = {"feishu": "飞书自定义机器人", "dingtalk": "钉钉自定义机器人",
                     "wecom": "企业微信机器人", "json": "通用 JSON", "text": "纯文本"}
WEBHOOK_URL_MAX = 1000
TITLE_MAX = 200          # AutoDocker 侧按字符数限制
BODY_MAX = 8192          # 按字节数限制
MAX_SLOTS = 12
SLOT_KEEP_DAYS = 3
DEFAULT_TIMEOUT = 10

# 守护进程刚起来的这一小段时间不判阈值：此时 state.json 里可能还留着上次
# 运行时的转速，容易一启动就误报。
WARMUP_SECONDS = 90
_STARTED = time.time()

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
def norm_channels(raw):
    """规整渠道列表：只留认识的、去重、保持固定顺序。

    返回空列表表示「不指定」，调用方会发 all 交给 AutoDocker 自己挑已就绪的。
    """
    if isinstance(raw, str):
        raw = [x for x in raw.split(",") if x.strip()]
    if not isinstance(raw, (list, tuple)):
        return []
    got = set()
    for x in raw:
        s = str(x or "").strip().lower()
        if s in CHANNELS:
            got.add(s)
    return [c for c in CHANNELS if c in got]


def norm_schedule(raw):
    """定时点规整：时间必须合法，至少选一项内容，同一时间只留一条。"""
    out, seen = [], set()
    if not isinstance(raw, (list, tuple)):
        return out
    for it in raw:
        if not isinstance(it, dict):
            continue
        t = str(it.get("time") or "").strip()
        if not _TIME_RE.match(t) or t in seen:
            continue
        item = {"time": t,
                "power": bool(it.get("power")),
                "traffic": bool(it.get("traffic")),
                "plan": bool(it.get("plan")),
                "weather": bool(it.get("weather"))}
        if not (item["power"] or item["traffic"] or item["plan"] or item["weather"]):
            continue
        seen.add(t)
        out.append(item)
        if len(out) >= MAX_SLOTS:
            break
    out.sort(key=lambda x: x["time"])
    return out


def norm_alert(raw):
    if not isinstance(raw, dict):
        raw = {}
    return {"enabled": bool(raw.get("enabled"))}


def norm_threshold(raw):
    if not isinstance(raw, dict):
        raw = {}
    # v1.9.4 及更早的配置里没有 hold_min，用它区分「老文件」和「新版存过的」。
    legacy = "hold_min" not in raw
    try:
        speed = int(float(raw.get("speed")))
    except (TypeError, ValueError):
        speed = 100
    # 老版默认阈值是 80%，而新版是 100% —— 没动过这一项的人升上来直接抬到 100，
    # 省得装完还得自己去页面改一遍。真手动设过 80 的，新版存一次就会带上
    # hold_min，之后不再被这段逻辑碰。
    if legacy and speed == 80:
        speed = 100
    speed = max(1, min(100, speed))
    # 连续满多少分钟才发。风扇偶尔冲一下高转速是正常的（比如临时拷大文件），
    # 只认「一直下不来」，否则每次尖峰都推一条，人就不看了。
    try:
        hold = int(float(raw.get("hold_min")))
    except (TypeError, ValueError):
        hold = 5
    hold = max(1, min(120, hold))
    try:
        cool = int(float(raw.get("cooldown_min")))
    except (TypeError, ValueError):
        cool = 30
    cool = max(1, min(1440, cool))
    return {"enabled": bool(raw.get("enabled")), "speed": speed,
            "hold_min": hold, "cooldown_min": cool}


def norm_base(base):
    """把用户填的地址规整成「到主机+端口为止」。

    允许他直接粘 `http://x:8080/api/push` —— 很多人会这么干，
    多出来的路径要剥掉，否则拼出 /api/push/api/push。
    """
    base = str(base or "").strip()
    if not re.match(r"^https?://", base, re.I):
        return ""
    base = base.rstrip("/")
    if base.lower().endswith("/api/push"):
        base = base[: -len("/api/push")].rstrip("/")
    return base


def norm_webhook(raw):
    """Webhook 配置规整：地址必须是 http(s)，格式只留认识的五种。"""
    if not isinstance(raw, dict):
        raw = {}
    url = str(raw.get("url") or "").strip()[:WEBHOOK_URL_MAX]
    if url and not re.match(r"^https?://", url, re.I):
        url = ""
    typ = str(raw.get("type") or "feishu").strip().lower()
    if typ not in WEBHOOK_TYPES:
        typ = "feishu"
    return {"enabled": bool(raw.get("enabled")), "url": url,
            "type": typ, "secret": str(raw.get("secret") or "").strip()[:200]}


def conf(cfg):
    n = (cfg or {}).get("notify") or {}
    return {
        "enabled": bool(n.get("enabled")),
        "base_url": norm_base(n.get("base_url")),
        "token": str(n.get("token") or "").strip()[:200],
        "channels": norm_channels(n.get("channels")),
        "schedule": norm_schedule(n.get("schedule")),
        "threshold": norm_threshold(n.get("threshold")),
        "alert": norm_alert(n.get("alert")),
        "webhook": norm_webhook(n.get("webhook")),
        "timeout": DEFAULT_TIMEOUT,
    }


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------
def _clip_bytes(s, limit):
    """按字节截断且不切坏 UTF-8 —— 中文一个字三字节，直接切会出乱码。"""
    b = s.encode("utf-8")
    if len(b) <= limit:
        return s
    return b[:limit].decode("utf-8", "ignore") + "…"


def _one(c, title, body, channel):
    """发一次请求到指定渠道，返回 {ok, sent, error}。"""
    url = c["base_url"] + "/api/push"
    payload = json.dumps({"title": title, "body": body, "channel": channel},
                         ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=payload, method="POST")
    req.add_header("Content-Type", "application/json")
    # 两个头都带：AutoDocker 都认，但不同语言/库默认只给其中一个
    req.add_header("X-Push-Token", c["token"])
    req.add_header("Authorization", "Bearer " + c["token"])
    try:
        with urllib.request.urlopen(req, timeout=c["timeout"]) as r:
            raw = r.read()
            data = {}
            if raw:
                try:
                    data = json.loads(raw.decode("utf-8", "replace"))
                except Exception:
                    data = {}
            return {"ok": bool(data.get("ok")), "sent": data.get("sent") or [],
                    "error": str(data.get("error") or "")}
    except urllib.error.HTTPError as e:
        # 401 令牌无效 / 403 未启用 / 400 参数错 / 502 渠道全挂 —— 都要把
        # 服务端给的原文带出来，否则用户只知道「失败了」，不知道改哪儿。
        msg, sent = "", []
        try:
            raw = e.read()
            data = json.loads(raw.decode("utf-8", "replace"))
            msg = str(data.get("error") or "")
            sent = data.get("sent") or []
        except Exception:
            pass
        if not msg:
            msg = {401: "令牌无效", 403: "推送接口未启用（请先在 AutoDocker 设置页生成令牌）",
                   404: "地址不对：找不到 /api/push"}.get(e.code, "HTTP %d" % e.code)
        return {"ok": False, "sent": sent, "error": msg}
    except urllib.error.URLError as e:
        return {"ok": False, "sent": [], "error": "连不上：%s" % (getattr(e, "reason", e),)}
    except OSError as e:
        # 连接被重置（端口没开、中间设备拦截）时 urlopen 有时直接抛裸 OSError，
        # 不会包成 URLError —— 不单独接住的话错误文本会只剩一句 WinError。
        return {"ok": False, "sent": [], "error": "连不上：%s" % e}
    except Exception as e:
        return {"ok": False, "sent": [], "error": str(e)}


def _webhook_one(c, title, body, override=None):
    """直接 POST 到自定义 Webhook，返回 {ok, sent, error}。"""
    w = c.get("webhook") or {}
    ov = override or {}
    url = str(ov.get("url") if "url" in ov else w.get("url") or "").strip()[:WEBHOOK_URL_MAX]
    typ = str(ov.get("type") if "type" in ov else w.get("type") or "feishu").strip().lower()
    secret = str(ov.get("secret") if "secret" in ov else w.get("secret") or "").strip()[:200]
    if typ not in WEBHOOK_TYPES:
        typ = "feishu"
    label = WEBHOOK_TYPE_TEXT[typ]
    if not re.match(r"^https?://", url, re.I):
        return {"ok": False, "sent": [], "error": "Webhook：未填写有效的 http(s) 地址"}

    text = _clip_bytes((title or "").strip() + "\n" + (body or "").strip(), BODY_MAX)
    headers = {"Content-Type": "application/json"}
    ts = str(int(time.time()))

    if typ == "feishu":
        data = {"msg_type": "text", "content": {"text": text}}
        if secret:
            # 飞书加签：HMAC-SHA256(key = timestamp + "\n" + secret, msg = 空)
            s = ts + "\n" + secret
            sign = base64.b64encode(
                hmac.new(s.encode("utf-8"), digestmod=hashlib.sha256).digest()
            ).decode("ascii")
            headers["X-Lark-Timestamp"] = ts
            headers["X-Lark-Signature"] = sign
        payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
    elif typ == "dingtalk":
        data = {"msgtype": "text", "text": {"content": text}}
        if secret:
            # 钉钉加签：HMAC-SHA256(key = secret, msg = timestamp + "\n" + secret)
            s = ts + "\n" + secret
            digest = hmac.new(secret.encode("utf-8"), s.encode("utf-8"), hashlib.sha256).digest()
            sign = urllib.parse.quote_plus(base64.b64encode(digest).decode("ascii"))
            url += ("&" if "?" in url else "?") + "timestamp=" + ts + "&sign=" + sign
        payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
    elif typ == "wecom":
        payload = json.dumps({"msgtype": "text", "text": {"content": text}},
                             ensure_ascii=False).encode("utf-8")
    elif typ == "json":
        payload = json.dumps({"title": title, "text": text, "content": text,
                              "body": body, "timestamp": int(time.time())},
                             ensure_ascii=False).encode("utf-8")
    else:  # text —— ntfy 一类只吃纯文本的 webhook
        headers["Content-Type"] = "text/plain; charset=utf-8"
        payload = text.encode("utf-8")

    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=c.get("timeout") or DEFAULT_TIMEOUT) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            d = json.loads(e.read().decode("utf-8", "replace"))
            if isinstance(d, dict):
                detail = str(d.get("errmsg") or d.get("StatusMessage")
                             or d.get("message") or d.get("error") or "")
        except Exception:
            pass
        return {"ok": False, "sent": [],
                "error": "%s：%s" % (label, detail or ("HTTP %d" % e.code))}
    except (urllib.error.URLError, OSError) as e:
        return {"ok": False, "sent": [],
                "error": "%s：连不上 —— %s" % (label, getattr(e, "reason", e))}
    except Exception as e:
        return {"ok": False, "sent": [], "error": "%s：%s" % (label, e)}

    # 飞书 / 钉钉 / 企微即便回 200，业务错误也藏在 JSON 错误码里；
    # 自建接口只按 HTTP 状态码判定，免得把 {"code":200} 误当失败。
    if typ in ("feishu", "dingtalk", "wecom") and raw:
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except Exception:
            data = {}
        if isinstance(data, dict):
            pairs = (("StatusCode", "StatusMessage"), ("code", "message")) \
                if typ == "feishu" else (("errcode", "errmsg"),)
            for k, msgk in pairs:
                if k in data:
                    try:
                        v = int(data[k])
                    except (TypeError, ValueError):
                        continue
                    if v != 0:
                        detail = str(data.get(msgk) or "发送失败")
                        return {"ok": False, "sent": [],
                                "error": "%s：%s(%d)" % (label, detail, v)}
                    break
    return {"ok": True, "sent": [{"channel": "webhook:" + typ, "ok": True}], "error": ""}


def push(c, title, body, channels=None, transport=None):
    """推一条消息。transport=None 表示按配置发所有已启用通道，也可只发其中一路。"""
    if transport not in (None, "autodocker", "webhook"):
        transport = None
    title = (title or "").strip()[:TITLE_MAX]
    body = _clip_bytes((body or "").strip(), BODY_MAX)
    if not title and not body:
        return {"ok": False, "sent": [], "error": "标题与正文都为空"}

    do_ad = transport in (None, "autodocker") and c.get("enabled")
    do_wh = transport in (None, "webhook") and (c.get("webhook") or {}).get("enabled")
    if not do_ad and not do_wh:
        return {"ok": False, "sent": [], "error": "没有启用的推送方式"}

    sent, errors, any_ok = [], [], False
    if do_ad:
        if not c.get("base_url"):
            errors.append("AutoDocker：未填写推送地址")
        elif not c.get("token"):
            errors.append("AutoDocker：未填写推送令牌")
        else:
            chans = norm_channels(channels if channels is not None else c.get("channels"))
            # 没选 或 四个全选 → 发 all，交给 AutoDocker 挑已就绪的渠道。
            # 中间档（1~3 个）AutoDocker 不支持，只能拆请求。
            targets = ["all"] if (not chans or len(chans) == len(CHANNELS)) else chans
            for ch in targets:
                r = _one(c, title, body, ch)
                if r.get("ok"):
                    any_ok = True
                sent.extend(r.get("sent") or [])
                if not r.get("ok"):
                    errors.append("%s：%s" % (CHANNEL_TEXT.get(ch, ch),
                                              r.get("error") or "发送失败"))
    if do_wh:
        r = _webhook_one(c, title, body)
        if r.get("ok"):
            any_ok = True
        sent.extend(r.get("sent") or [])
        if not r.get("ok"):
            errors.append(r.get("error") or "Webhook：发送失败")
    return {"ok": any_ok, "sent": sent, "error": "" if any_ok else "；".join(errors)}


# ---------------------------------------------------------------------------
# 内容组装
#
# 四个渠道的渲染能力各不相同，这里只能取交集：飞书是纯 text，Telegram 走
# HTML parse_mode 但正文会被整体转义（写 <b> 会原样露出来），钉钉是卡片参数，
# 企微是 markdown（不认 emoji 以外的复杂语法）。所以排版只用「emoji + 换行 +
# 全角缩进 + 分隔线」这类纯字符手段，不用 * 加粗、# 标题、- 列表 —— 那些在
# 至少一个渠道上会露出原文。
# ---------------------------------------------------------------------------
SEP = "────────────────"      # 16 个 U+2500，约等于手机气泡的一整行宽
IND = "\u3000\u3000"          # 块内数据行的缩进（全角双空格）
GAP = "\u3000"                # 标签与数值之间（全角单空格）


def _block(title, rows):
    """一个区块：标题行 + 缩进后的数据行。"""
    return [title] + [IND + r for r in rows]


def _fmt_kwh(v):
    return "%.3f" % v if abs(v) < 1 else "%.2f" % v


def _fmt_bytes(n):
    """按量级收小数位。

    手机气泡一行只放得下二十来个半角宽，「839.44 MB」这种六位数字加上标签和
    缩进就会折行、把 MB 甩到下一行 —— 这是之前排版最难看的地方，所以越大的
    量级小数位越少：三位数取整，两位数留一位，个位数才留两位。
    """
    try:
        n = float(n)
    except (TypeError, ValueError):
        return "—"
    units = ("B", "KB", "MB", "GB", "TB")
    i = 0
    while n >= 1024 and i < len(units) - 1:
        n /= 1024.0
        i += 1
    if i == 0 or n >= 100:
        s = "%.0f" % n
    elif n >= 10:
        s = "%.1f" % n
    else:
        s = "%.2f" % n
    # 999.94 MB 收成整数会变成「1000 MB」，看着别扭，哪怕还没到 1024 也进位
    if s == "1000" and i < len(units) - 1:
        i += 1
        s = "1.00"
    return s + " " + units[i]


def _fmt_ts(ts):
    try:
        return time.strftime("%m-%d %H:%M", time.localtime(float(ts)))
    except (TypeError, ValueError, OSError):
        return "—"


def _yesterday_power(cfg, now=None):
    """昨天（自然日）的耗电与电费。返回 dict，缺数据时 ok=False，不编数。"""
    try:
        import energy
        s = energy.summary(cfg, 3)
        days = s.get("days") or []
        rec = days[-2] if len(days) >= 2 else None
    except Exception as e:
        return {"ok": False, "rows": ["读取失败（%s）" % e]}
    if not rec or rec.get("kwh") is None:
        return {"ok": False, "rows": ["昨天没有数据"]}
    rows = ["电量" + GAP + _fmt_kwh(float(rec.get("kwh") or 0)) + " kWh",
            "电费" + GAP + "¥%.2f" % float(rec.get("cost") or 0)]
    if rec.get("avg_w") is not None:
        rows.append("平均" + GAP + "%s W" % rec["avg_w"])
    return {"ok": True, "rows": rows}


def _yesterday_traffic(cfg):
    try:
        import netflow
        s = netflow.summary(cfg, 3)
        days = s.get("days") or []
        rec = days[-2] if len(days) >= 2 else None
    except Exception as e:
        return {"ok": False, "rows": ["读取失败（%s）" % e]}
    if not rec or rec.get("rx") is None:
        return {"ok": False, "rows": ["昨天没有数据"]}
    rx, tx = float(rec.get("rx") or 0), float(rec.get("tx") or 0)
    # 上下行拆两行。写在一行「↓ 839.44 MB　↑ 102.48 MB」会超宽，飞书直接把
    # 后一个 MB 折到下一行，看着像排版断了。
    return {"ok": True,
            "rows": ["下行" + GAP + _fmt_bytes(rx),
                     "上行" + GAP + _fmt_bytes(tx),
                     "合计" + GAP + _fmt_bytes(rx + tx)]}


def _plan_info():
    try:
        import powersched
        st = powersched.status()
    except Exception as e:
        return {"ok": False, "rows": ["读取失败（%s）" % e]}
    on, off = st.get("next_on"), st.get("next_off")
    if not on and not off:
        enabled = bool((st.get("plan") or {}).get("enabled"))
        return {"ok": False,
                "rows": ["没有启用的开关机计划" if enabled else "定时开关机总开关已关闭"]}
    rows = []
    if on:
        rows.append("开机" + GAP + _fmt_ts(on))
    if off:
        rows.append("关机" + GAP + _fmt_ts(off))
    return {"ok": True, "rows": rows}


def _weather_daily_rows(now=None):
    """日报里的天气块：实况 + 今明后三天 + 生效预警（有才写）。读天气缓存，不打接口。"""
    try:
        import weather
        cache = weather.read_cache() or {}
    except Exception as e:
        return ["读取失败（%s）" % e]
    if not cache.get("ok"):
        msg = str(cache.get("error") or "").strip()
        return ["暂缺：" + (msg[:40] if msg else "还没配置天气，见概览页")]
    rows = []
    n = cache.get("now") or {}
    if n.get("text") or n.get("temp") is not None:
        seg = "实况" + GAP + (n.get("text") or "—")
        if n.get("temp") is not None:
            seg += GAP + "%d°C" % round(float(n["temp"]))
        rows.append(seg)
    daily = cache.get("daily") or []
    today = time.strftime("%Y-%m-%d", time.localtime(now or time.time()))
    aligned = bool(daily) and (daily[0].get("date") == today)
    labels = ["今天", "明天", "后天"] if aligned else []
    for i, d in enumerate(daily[:3]):
        lab = labels[i] if i < len(labels) else (str(d.get("date") or "")[5:] or "第%d天" % (i + 1))
        seg = lab + GAP + (d.get("text") or "—")
        lo, hi = d.get("temp_min"), d.get("temp_max")
        if lo is not None and hi is not None:
            seg += GAP + "%d~%d°C" % (round(float(lo)), round(float(hi)))
        rows.append(seg)
    warns = cache.get("warnings") or []
    if warns:
        names = []
        for w in warns[:3]:
            nm = (str(w.get("level") or "") + str(w.get("type") or "")).strip() \
                or str(w.get("title") or "预警").strip()
            names.append(nm)
        tail = "、".join(names)
        if len(warns) > 3:
            tail += " 等 %d 条" % len(warns)
        rows.append("预警" + GAP + tail)
    if not rows:
        rows.append("暂无数据")
    return rows


def build_daily(cfg, item, now=None):
    """拼一条「日报」。只包含这一项勾选的内容，缺数据的项如实标注。

    排版：每个项目单独成块，块尾横贯一条分隔线，块内数据行统一缩进、标签
    固定两个字（电量/电费/平均、下行/上行/合计、开机/关机）。这样竖着看是
    一列对齐的数字，横着看不超宽 —— 手机气泡里既不会折行，也能一眼分出
    哪几行属于同一个项目。
    """
    now = now or time.time()
    ymd = time.strftime("%m-%d", time.localtime(now - 86400))

    blocks = []
    if item.get("power"):
        blocks.append(_block("⚡ 功耗", _yesterday_power(cfg, now)["rows"]))
    if item.get("traffic"):
        blocks.append(_block("🌐 流量", _yesterday_traffic(cfg)["rows"]))
    if item.get("plan"):
        blocks.append(_block("⏰ 开关机计划", _plan_info()["rows"]))
    if item.get("weather"):
        blocks.append(_block("🌤 天气预报", _weather_daily_rows(now)))

    lines = []
    for b in blocks:
        lines.extend(b)
        lines.append(SEP)     # 每块尾部封线，页脚就被自然隔开了
    lines.append("🕘 " + time.strftime("%H:%M", time.localtime(now)) + " 自动汇总")

    title = "📊 G2飞牛助手 日报 · " + ymd
    return title, "\n".join(lines)


def _fmt_span(sec):
    """持续时间说人话：5 分钟 / 1 小时 20 分钟。"""
    sec = int(max(0, sec))
    if sec < 3600:
        return "%d 分钟" % max(1, sec // 60)
    h, m = sec // 3600, (sec % 3600) // 60
    return "%d 小时 %d 分钟" % (h, m) if m else "%d 小时" % h


def build_threshold(fan_state, speed, limit, now=None, held=None):
    now = now or time.time()
    rows = []
    if fan_state.get("cpu_temp") is not None:
        rows.append("核心" + GAP + "%s°C" % fan_state["cpu_temp"])
    if fan_state.get("hdd_temp") is not None:
        rows.append("硬盘" + GAP + "%s°C" % fan_state["hdd_temp"])
    if not rows:
        rows.append("温度读不到")
    rows.append("阈值" + GAP + "%d%%" % limit)
    # 转速与持续时长已经在标题里说过了，正文只补温度与阈值
    lines = _block("🌡 当前温度", rows) + [
        SEP, "🕘 " + time.strftime("%m-%d %H:%M", time.localtime(now))]
    if held:
        title = "🔥 风扇转速 %d%%，持续 %s" % (speed, _fmt_span(held))
    else:
        title = "🔥 风扇转速 %d%%，已超过阈值 %d%%" % (speed, limit)
    return title, "\n".join(lines)


# 气象预警级别：红 > 橙 > 黄 > 蓝
_LEVEL_EMOJI = {"红": "🔴", "橙": "🟠", "黄": "🟡", "蓝": "🔵"}
_LEVEL_RANK = {"红": 0, "橙": 1, "黄": 2, "蓝": 3}


def _level_color(level):
    s = str(level or "")
    for k in ("红", "橙", "黄", "蓝"):
        if k in s:
            return k
    low = s.lower()
    for k, c in (("red", "红"), ("orange", "橙"), ("yellow", "黄"), ("blue", "蓝")):
        if k in low:
            return c
    return ""


def warn_key(w):
    """同一条预警的唯一键：优先平台 id，其次标题/灾种 + 级别 + 发布时间。"""
    wid = str(w.get("id") or "").strip()
    if wid:
        return wid[:120]
    parts = [str(w.get("title") or w.get("type") or "").strip(),
             str(w.get("level") or "").strip(),
             str(w.get("issue_time") or "").strip()]
    return "|".join(parts)[:160]


def build_warning(warns, cache=None, now=None):
    """气象预警推送。多条合并成一条，级别高的排前面。"""
    now = now or time.time()
    cache = cache or {}
    ws = [w for w in (warns or []) if isinstance(w, dict)]
    ws.sort(key=lambda w: _LEVEL_RANK.get(_level_color(w.get("level")), 9))
    place = str(cache.get("location") or cache.get("city") or "").strip()
    lines = []
    for w in ws[:3]:
        lv = _level_color(w.get("level"))
        typ = str(w.get("type") or "").strip()
        emo = _LEVEL_EMOJI.get(lv, "⚠️")
        if typ:
            head = emo + " " + typ + (("（%s色预警）" % lv) if lv else "")
        else:
            head = emo + " " + (str(w.get("title") or "气象预警").strip())
        rows = []
        it = str(w.get("issue_time") or "").strip()
        if it:
            rows.append("发布" + GAP + it)
        desc = " ".join(str(w.get("description") or "").split())
        if desc:
            rows.append("说明" + GAP + (desc[:56] + "…" if len(desc) > 56 else desc))
        lines += _block(head, rows or ["已生效"])
        lines.append(SEP)
    if len(ws) > 3:
        lines.append("… 另有 %d 条预警" % (len(ws) - 3))
        lines.append(SEP)
    lines.append("🕘 " + time.strftime("%m-%d %H:%M", time.localtime(now)))
    title = "⚠️ 气象预警 %d 条" % len(ws) + ((" · " + place) if place else "")
    return title, "\n".join(lines)


# ---------------------------------------------------------------------------
# 状态（去重 + 冷却）
# ---------------------------------------------------------------------------
def load_state():
    data = {}
    if os.path.isfile(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = {}
    if not isinstance(data, dict):
        data = {}
    slots = data.get("slots")
    if not isinstance(slots, dict):
        slots = {}
    clean = {}
    for k, v in slots.items():
        try:
            clean[str(k)] = float(v)
        except (TypeError, ValueError):
            continue
    try:
        thr = float(data.get("threshold_ts") or 0)
    except (TypeError, ValueError):
        thr = 0.0
    # 这一轮超阈值的起始时刻，用来判「连续满了 N 分钟」。掉下阈值就清零。
    try:
        since = float(data.get("threshold_since") or 0)
    except (TypeError, ValueError):
        since = 0.0
    last = data.get("last")
    # 已推送过的气象预警（键 -> 推送时刻），同一条预警只提醒一次
    alerted = {}
    raw_alerted = data.get("alerted")
    if isinstance(raw_alerted, dict):
        for k, v in raw_alerted.items():
            try:
                alerted[str(k)] = float(v)
            except (TypeError, ValueError):
                continue
    try:
        retry = float(data.get("alert_retry_after") or 0)
    except (TypeError, ValueError):
        retry = 0.0
    return {"v": 1, "slots": clean, "threshold_ts": thr,
            "threshold_since": since, "alerted": alerted,
            "alert_retry_after": retry,
            "last": last if isinstance(last, dict) else {}}


def save_state(st):
    try:
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, STATE_FILE)
        return True
    except Exception:
        return False


def _prune(st, now=None):
    """去重键只留最近几天，别让文件无限长。"""
    now = now or time.time()
    cutoff = time.strftime("%Y-%m-%d", time.localtime(now - SLOT_KEEP_DAYS * 86400))
    slots = st.get("slots") or {}
    for k in list(slots.keys()):
        if k[:10] < cutoff:
            del slots[k]
    # 已推送的预警键保留两周；预警本身一般也就几小时到几天
    alerted = st.get("alerted")
    if isinstance(alerted, dict):
        cut = now - 14 * 86400
        for k in list(alerted.keys()):
            try:
                if float(alerted[k]) < cut:
                    del alerted[k]
            except (TypeError, ValueError):
                del alerted[k]
    return st


# ---------------------------------------------------------------------------
# 主循环调用
# ---------------------------------------------------------------------------
def tick(cfg, fan_state=None, now=None):
    """跑一轮检查：到点的定时推送 + 阈值推送。返回本轮真正发出去的记录。"""
    c = conf(cfg)
    if not (c["enabled"] or c["webhook"]["enabled"]):
        return []

    now = now or time.time()
    st = load_state()
    dirty = False
    fired = []

    hhmm = time.strftime("%H:%M", time.localtime(now))
    day = time.strftime("%Y-%m-%d", time.localtime(now))

    for item in c["schedule"]:
        if item["time"] != hhmm:
            continue
        key = day + " " + hhmm
        if key in st["slots"]:
            continue
        title, body = build_daily(cfg, item, now)
        r = push(c, title, body)
        st["slots"][key] = now
        st["last"] = {"ts": now, "kind": "schedule", "title": title,
                      "ok": r["ok"], "error": r["error"], "sent": r["sent"]}
        dirty = True
        fired.append({"kind": "schedule", "time": hhmm, "title": title,
                      "ok": r["ok"], "error": r["error"], "sent": r["sent"]})

    t = c["threshold"]
    # 开机全速期间不判阈值：那一段本来就是故意拉满的，报了也是噪音。
    if not t["enabled"]:
        # 关掉告警后再打开，不该拿关闭之前的计时继续算
        if st.get("threshold_since"):
            st["threshold_since"] = 0.0
            dirty = True
    elif fan_state is not None and now - _STARTED > WARMUP_SECONDS:
        speed = fan_state.get("current_speed")
        if speed is None:
            speed = fan_state.get("target_speed")
        try:
            speed = int(speed)
        except (TypeError, ValueError):
            speed = None
        over = (speed is not None and speed >= t["speed"]
                and not fan_state.get("boot_boost_active")
                and not fan_state.get("paused"))
        if not over:
            # 掉下阈值、被暂停、或正处在开机全速里 —— 连续性断了，计时清零。
            if st.get("threshold_since"):
                st["threshold_since"] = 0.0
                dirty = True
        else:
            since = float(st.get("threshold_since") or 0)
            # 超过一天的老时间戳不认（中间可能关过机，连续性无从谈起）
            if since <= 0 or now - since > 86400:
                since = now
                st["threshold_since"] = since
                dirty = True
            held = now - since
            if (held >= t["hold_min"] * 60
                    and now - float(st.get("threshold_ts") or 0) >= t["cooldown_min"] * 60):
                title, body = build_threshold(fan_state, speed, t["speed"], now, held)
                r = push(c, title, body)
                st["threshold_ts"] = now
                st["threshold_since"] = now   # 发出去之后重新计时
                st["last"] = {"ts": now, "kind": "threshold", "title": title,
                              "ok": r["ok"], "error": r["error"], "sent": r["sent"]}
                dirty = True
                fired.append({"kind": "threshold", "speed": speed, "title": title,
                              "held": int(held),
                              "ok": r["ok"], "error": r["error"], "sent": r["sent"]})

    # 气象预警：天气缓存里出现没推过的预警 → 合并推一条。同一条只提醒一次；
    # 释放后再出现（新的发布时间 / 新 id）会重新提醒。
    if c["alert"]["enabled"] and now - _STARTED > WARMUP_SECONDS:
        try:
            retry_after = float(st.get("alert_retry_after") or 0)
        except (TypeError, ValueError):
            retry_after = 0.0
        if now >= retry_after:
            try:
                import weather
                wcache = weather.read_cache() or {}
            except Exception:
                wcache = {}
            if wcache.get("ok"):
                alerted = st.get("alerted")
                if not isinstance(alerted, dict):
                    alerted = {}
                    st["alerted"] = alerted
                fresh = []
                for w in (wcache.get("warnings") or []):
                    if not isinstance(w, dict):
                        continue
                    k = warn_key(w)
                    if k and k not in alerted:
                        fresh.append(w)
                if fresh:
                    title, body = build_warning(fresh, wcache, now)
                    r = push(c, title, body)
                    st["last"] = {"ts": now, "kind": "alert", "title": title,
                                  "ok": r["ok"], "error": r["error"], "sent": r["sent"]}
                    fired.append({"kind": "alert", "title": title, "count": len(fresh),
                                  "ok": r["ok"], "error": r["error"], "sent": r["sent"]})
                    dirty = True
                    if r["ok"]:
                        for w in fresh:
                            k = warn_key(w)
                            if k:
                                alerted[k] = now
                    else:
                        # 推送渠道挂了：5 分钟后再重试，别每 20 秒捶一次
                        st["alert_retry_after"] = now + 300

    if dirty:
        _prune(st, now)
        save_state(st)
    return fired


def test(cfg, overrides=None, mode=None):
    """页面上的「发一条测试」。overrides 让用户填完还没保存就能先验。"""
    c = conf(cfg)
    o = overrides or {}
    stamp = "🕘 " + time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    if mode == "webhook":
        w = dict(c["webhook"])
        w["enabled"] = True
        for k in ("url", "type", "secret"):
            if k in o:
                w[k] = o[k]
        c["webhook"] = norm_webhook(w)
        body = ("✅ Webhook 地址与格式都通了。\n"
                + SEP + "\n" + stamp
                + "\n这条消息由 G2飞牛助手的「发送测试」发出。")
        return push(c, "✅ G2飞牛助手 Webhook 测试", body, transport="webhook")
    if o.get("base_url") is not None:
        c["base_url"] = norm_base(o.get("base_url"))
    if o.get("token") is not None:
        c["token"] = str(o.get("token") or "").strip()[:200]
    if o.get("channels") is not None:
        c["channels"] = norm_channels(o.get("channels"))
    c["enabled"] = True   # 测试按钮不受总开关限制，填完没保存也能先验
    body = ("✅ 地址、令牌、渠道都通了。\n"
            + SEP + "\n"
            + stamp
            + "\n这条消息由 G2飞牛助手的「发送测试」发出。")
    return push(c, "✅ G2飞牛助手 连接测试", body, transport="autodocker")


def last_result():
    st = load_state()
    return {"last": st.get("last") or {}, "threshold_ts": st.get("threshold_ts") or 0,
            "threshold_since": st.get("threshold_since") or 0,
            "slots": sorted((st.get("slots") or {}).keys())[-5:]}
