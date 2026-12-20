#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""天气预报与气象预警 —— 对接晴川观象（qc-meteo）开放 API。

数据源：https://meteo.weishenai.cn
  GET /api/v1/meteo/weather?city=<城市>&days=7&hours=24&model=ecmwf_ifs025&timezone=Asia/Shanghai
  鉴权：Authorization: Bearer qc_live_xxx（Token 用户自己去官网注册领取，填在页面上）

设计原则：
1. 纯标准库，不装 qc-meteo CLI —— 应用包里不该再拖一个外部 Python 包。
2. 抓取结果落盘缓存（var/weather_cache.json）：Web 页面、推送线程读同一份，
   不必每次打开页面都打一次 API（免费额度有限，接口也不快）。
3. 失败不抛给调用方：返回带 state / error 的结构，上次成功的数据保留，
   页面照常显示并注明「已过期」。
4. 接口的 ok 恒为 True（表示「这次查询本身算出来了」），有没有数据、为什么
   没有，看 state / error —— 前端把 ok:false 当请求失败会把整页数据吞掉。
"""
import datetime
import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

PKGVAR = os.environ.get("FAN_PKGVAR", "/var/apps/FanControl/var")
CACHE_FILE = os.path.join(PKGVAR, "weather_cache.json")
GEO_FILE = os.path.join(PKGVAR, "weather_geo.json")
LOCK_FILE = os.path.join(PKGVAR, "weather.lock")

API_BASE = "https://meteo.weishenai.cn"
TTL = 600                # 成功：10 分钟内不重复请求
RETRY_FAIL = 120         # 失败（5xx / 超时 / 限流）：2 分钟后再试，别干等 10 分钟
GEO_TTL = 30 * 86400     # 城市 → adcode 解析结果缓存 30 天
TIMEOUT = 12
DAYS = 7
MODEL = "ecmwf_ifs025"
_MEM_LOCK = threading.Lock()

WEATHER_DEFAULT = {"enabled": False, "token": "", "city": ""}


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
def norm_conf(cfg):
    w = (cfg or {}).get("weather")
    if not isinstance(w, dict):
        w = {}
    token = str(w.get("token") or "").strip()[:200]
    city = str(w.get("city") or "").strip()[:64]
    enabled = bool(w.get("enabled"))
    return {
        "enabled": enabled,
        "token": token,
        "city": city,
        "base_url": str(w.get("base_url") or "").strip().rstrip("/") or API_BASE,
        "configured": bool(enabled and token and city),
    }


# ---------------------------------------------------------------------------
# 缓存读写（原子替换，两个进程同时写也不会读到半个文件）
# ---------------------------------------------------------------------------
def read_cache():
    try:
        if os.path.isfile(CACHE_FILE):
            with open(CACHE_FILE, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                return d
    except Exception:
        pass
    return {}


def write_cache(obj):
    try:
        os.makedirs(os.path.dirname(CACHE_FILE), exist_ok=True)
        tmp = CACHE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, CACHE_FILE)
        return True
    except Exception:
        return False


def _read_json_file(path):
    try:
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                return d
    except Exception:
        pass
    return {}


def _write_json_file(path, obj):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# 跨进程互斥：页面（server 进程）与守护进程（fand）可能同时到点拉取。
# 两个请求并发打同一 Token 容易触发服务端异常/限流，这里抢不到锁就复用缓存。
# ---------------------------------------------------------------------------
def _try_lock():
    """返回 (ok, fd)。Windows 没有 fcntl 时退化为进程内锁。"""
    try:
        os.makedirs(PKGVAR, exist_ok=True)
        fd = os.open(LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o644)
    except Exception:
        return True, None
    try:
        import fcntl
    except ImportError:
        return True, fd
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True, fd
    except Exception:
        try:
            os.close(fd)
        except Exception:
            pass
        return False, None


def _unlock(fd):
    if fd is None:
        return
    try:
        os.close(fd)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------
def _http_json(url, token, timeout=TIMEOUT):
    headers = {"Accept": "application/json", "User-Agent": "FanControl"}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
        try:
            return {"ok": True, "status": 200, "data": json.loads(raw.decode("utf-8", "replace")),
                    "error": "", "state": "ok"}
        except ValueError:
            return {"ok": False, "status": 200, "data": None,
                    "error": "返回的不是 JSON", "state": "error"}
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            body = e.read().decode("utf-8", "replace")
            try:
                o = json.loads(body)
                d = o.get("reason") or o.get("detail") or o.get("error") or ""
                if not isinstance(d, str):
                    d = ""
                detail = d.strip()
            except Exception:
                # nginx / 网关的 500 页面多半是 HTML，只取 <title>，别把整页标签糊到页面上
                if "<" in body and ">" in body:
                    m = re.search(r"<title>([^<]+)</title>", body, re.I)
                    detail = (m.group(1).strip() if m else "") or "服务端返回了错误页面"
                else:
                    detail = body.strip()[:120]
        except Exception:
            pass
        if e.code in (401, 403):
            msg = ("Token 无效或未授权" if e.code == 401 else "Token 无权访问该接口")
            msg += ("（%s）" % detail if detail else "")
            return {"ok": False, "status": e.code, "data": None, "error": msg, "state": "auth"}
        if e.code == 429:
            return {"ok": False, "status": 429, "data": None,
                    "error": "请求太频繁，被限流了（2 分钟后自动重试）", "state": "error"}
        if e.code >= 500:
            msg = "气象服务暂时异常（HTTP %d）" % e.code
            if detail:
                msg += "：%s" % detail
            return {"ok": False, "status": e.code, "data": None,
                    "error": msg, "state": "error"}
        msg = "接口返回 HTTP %d" % e.code + ("：%s" % detail if detail else "")
        return {"ok": False, "status": e.code, "data": None, "error": msg, "state": "error"}
    except urllib.error.URLError as e:
        return {"ok": False, "status": 0, "data": None,
                "error": "连不上晴川观象：%s" % (getattr(e, "reason", e),), "state": "error"}
    except OSError as e:
        # 连接被重置时 urlopen 有时直接抛裸 OSError，不包成 URLError
        return {"ok": False, "status": 0, "data": None,
                "error": "连不上晴川观象：%s" % e, "state": "error"}
    except Exception as e:
        return {"ok": False, "status": 0, "data": None, "error": str(e), "state": "error"}


def _resolve_city(base_url, city, now=None):
    """用公开的 /cities 接口把城市名换成官方 adcode（免 Token，结果缓存 30 天）。

    直接用 city 让服务端做模糊匹配，重名/带「市」「区」时容易踩到它的异常分支；
    换成 adcode 是精确坐标，请求更稳，也免得每次都让服务端再查一遍地名库。
    """
    now = now or time.time()
    geo_db = _read_json_file(GEO_FILE)
    key = city.strip()
    hit = geo_db.get(key)
    if (isinstance(hit, dict) and hit.get("adcode")
            and hit.get("latitude") is not None and hit.get("longitude") is not None
            and now - float(hit.get("ts") or 0) < GEO_TTL):
        return hit

    q = urllib.parse.urlencode({"q": key, "limit": "1"})
    r = _http_json(base_url + "/api/v1/meteo/cities?" + q, "", timeout=8)
    if not r["ok"]:
        return hit if isinstance(hit, dict) else None
    d = r.get("data")
    if isinstance(d, dict) and isinstance(d.get("data"), dict):
        d = d["data"]
    items = d.get("cities") if isinstance(d, dict) else None
    if not isinstance(items, list) or not items or not isinstance(items[0], dict):
        return hit if isinstance(hit, dict) else None
    it = items[0]
    adcode = str(it.get("adcode") or "").strip()
    if not adcode:
        return hit if isinstance(hit, dict) else None
    geo = {
        "city": key,
        "adcode": adcode,
        "name": str(it.get("name") or ""),
        "display_name": str(it.get("display_name") or ""),
        "latitude": _coord(it.get("latitude")),
        "longitude": _coord(it.get("longitude")),
        "timezone": str(it.get("timezone") or ""),
        "ts": now,
    }
    try:
        if len(geo_db) > 64:
            geo_db = {}
        geo_db[key] = geo
        _write_json_file(GEO_FILE, geo_db)
    except Exception:
        pass
    return geo


# ---------------------------------------------------------------------------
# 响应解析（防御式：字段名按文档与 CLI 实测口径，缺的给 None / 空串）
# ---------------------------------------------------------------------------
def _pick_text(*vals):
    for v in vals:
        if v is None:
            continue
        s = str(v).strip()
        if s:
            return s
    return ""


def _num(*vals):
    for v in vals:
        if v is None or isinstance(v, bool):
            continue
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if f == f and f not in (float("inf"), float("-inf")):
            return int(f) if f == int(f) else round(f, 2)
    return None


def _coord(v):
    """经纬度保留原始精度（不要走 _num 的两位四舍五入）。"""
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f or abs(f) > 180:
        return None
    return f


def _fmt_issue_time(s):
    """把接口的 ISO 时间（2026-12-19T16:50:00+08:00）压成 12-19 16:50，免得推送撑破行宽。"""
    s = str(s or "").strip()
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})", s)
    if m:
        return "%s-%s %s:%s" % (m.group(2), m.group(3), m.group(4), m.group(5))
    return s


def _parse_warns_list(raw_warns):
    warns = []
    if not isinstance(raw_warns, list):
        return warns
    for w in raw_warns:
        if not isinstance(w, dict):
            continue
        warns.append({
            "id": _pick_text(w.get("id"), w.get("guid"), w.get("alert_id")),
            "title": _pick_text(w.get("title"), w.get("headline")),
            "level": _pick_text(w.get("level"), w.get("level_name"), w.get("color")),
            "type": _pick_text(w.get("type"), w.get("category")),
            "issue_time": _fmt_issue_time(_pick_text(
                w.get("issue_time"), w.get("issued"), w.get("pub_time"), w.get("sendTime"))),
            "description": _pick_text(w.get("description"), w.get("text"), w.get("content")),
        })
    return warns


# WMO 天气码 → 中文（数值预报降级用）
_WMO_TEXT = {
    0: "晴", 1: "晴间多云", 2: "多云", 3: "阴",
    45: "雾", 48: "雾凇",
    51: "小毛毛雨", 53: "毛毛雨", 55: "大毛毛雨", 56: "冻毛毛雨", 57: "强冻毛毛雨",
    61: "小雨", 63: "中雨", 65: "大雨", 66: "冻雨", 67: "强冻雨",
    71: "小雪", 73: "中雪", 75: "大雪", 77: "米雪",
    80: "小阵雨", 81: "阵雨", 82: "强阵雨", 85: "小阵雪", 86: "大阵雪",
    95: "雷阵雨", 96: "雷阵雨伴冰雹", 99: "强雷阵雨伴冰雹",
}
_DIR8 = ("北", "东北", "东", "东南", "南", "西南", "西", "西北")
_BEAUFORT = (0.3, 1.6, 3.4, 5.5, 8.0, 10.8, 13.9, 17.2, 20.8, 24.5, 28.5, 32.7)


def _code_text(c):
    try:
        return _WMO_TEXT.get(int(c), "")
    except (TypeError, ValueError):
        return ""


def _wmo_rank(c):
    try:
        c = int(c)
    except (TypeError, ValueError):
        return -1
    if c >= 95:
        return 6
    if c in (56, 57, 66, 67, 71, 73, 75, 77, 85, 86):
        return 5
    if 80 <= c <= 82 or 61 <= c <= 65:
        return 4
    if 51 <= c <= 55:
        return 3
    if c in (45, 48):
        return 2
    if c == 3:
        return 1
    return 0


def _wind_dir(deg):
    try:
        d = float(deg) % 360.0
    except (TypeError, ValueError):
        return ""
    return _DIR8[int((d + 22.5) // 45.0) % 8] + "风"


def _wind_scale(ms):
    try:
        v = float(ms)
    except (TypeError, ValueError):
        return ""
    lv = 0
    for lim in _BEAUFORT:
        if v >= lim:
            lv += 1
        else:
            break
    return "%d级" % min(lv, 12)


def _unwrap_json(raw, marker):
    if isinstance(raw, dict) and isinstance(raw.get("data"), dict) and marker in raw["data"]:
        return raw["data"]
    return raw


def _sun_times(date_str, lat, lon, tz_hours=8.0):
    """NOAA 简化算法本地算日出/日落，返回 ("HH:MM","HH:MM")；缺坐标或极昼极夜给空串。"""
    try:
        y, m, d = [int(x) for x in str(date_str).split("-")[:3]]
        n = datetime.date(y, m, d).timetuple().tm_yday
        lat = float(lat)
        lon = float(lon)
    except Exception:
        return "", ""
    lng_hour = lon / 15.0
    res = []
    for rising in (True, False):
        try:
            t = n + ((6.0 if rising else 18.0) - lng_hour) / 24.0
            mth = 0.9856 * t - 3.289
            L = (mth + 1.916 * math.sin(math.radians(mth))
                 + 0.020 * math.sin(math.radians(2 * mth)) + 282.634) % 360.0
            ra = math.degrees(math.atan(0.91764 * math.tan(math.radians(L)))) % 360.0
            ra = (ra + (math.floor(L / 90.0) * 90.0 - math.floor(ra / 90.0) * 90.0)) / 15.0
            sin_dec = 0.39782 * math.sin(math.radians(L))
            cos_dec = math.cos(math.asin(sin_dec))
            cos_h = ((math.cos(math.radians(90.833)) - sin_dec * math.sin(math.radians(lat)))
                     / (cos_dec * math.cos(math.radians(lat))))
            if cos_h > 1 or cos_h < -1:
                res.append("")
                continue
            h_deg = (360.0 - math.degrees(math.acos(cos_h))) if rising else math.degrees(math.acos(cos_h))
            tt = h_deg / 15.0 + ra - 0.06571 * t - 6.622
            local = ((tt - lng_hour) % 24.0 + tz_hours) % 24.0
            hh = int(local)
            mm = int(round((local - hh) * 60.0))
            if mm >= 60:
                hh = (hh + 1) % 24
                mm = 0
            res.append("%02d:%02d" % (hh, mm))
        except Exception:
            res.append("")
    return res[0], res[1]


def _norm_hour(ts):
    """"2026-12-20T10:00" / "12-20 10:00" 统一成带 T 的整点串（前端取 HH 作刻度）。"""
    s = str(ts or "").strip()
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):\d{2}", s)
    if m:
        return "%s-%s-%sT%s:00" % m.groups()
    m = re.match(r"^(\d{2})-(\d{2})[T ](\d{2}):\d{2}", s)
    if m:
        return "0000-%s-%sT%s:00" % m.groups()
    m = re.match(r"^(\d{2}):\d{2}", s)
    if m:
        return "T%s:00" % m.group(1)
    return s


def _scale_num(s):
    m = re.search(r"\d+", str(s or ""))
    return int(m.group(0)) if m else None


def _calc_indices(now_d, daily, facts=None):
    """生活指数（穿衣 / 带伞 / 防晒 / 运动 / 洗车），口径对齐晴川观象官网。"""
    facts = facts or {}
    now_d = now_d or {}
    daily = daily or []
    out = []

    # 穿衣：按体感温度（缺则按气温）
    f = _num(now_d.get("feels_like"))
    if f is None:
        f = _num(now_d.get("temp"))
    if f is not None:
        f = float(f)
        if f <= -10:
            lv, tip = "严寒", "严冬天气，请穿羽绒服、棉衣内衬并配帽子手套"
        elif f <= 0:
            lv, tip = "寒冷", "天气寒冷，建议穿羽绒服、厚棉衣，注意头颈保暖"
        elif f <= 8:
            lv, tip = "冷", "气温较低，建议穿厚外套或毛衣，早晚注意添衣"
        elif f <= 15:
            lv, tip = "凉", "天气偏凉，建议穿风衣、夹克或薄毛衣"
        elif f <= 22:
            lv, tip = "舒适", "温度适宜，建议穿长袖衬衫或薄外套"
        elif f <= 28:
            lv, tip = "热", "天气较热，建议穿短袖或薄款衣物"
        else:
            lv, tip = "炎热", "天气炎热，建议穿轻薄透气衣物，注意防暑补水"
        out.append({"key": "dress", "name": "穿衣指数", "level": lv, "tip": tip})

    # 带伞：未来 24 小时累计降水量（无逐时数据时退回今日降水）
    rain24 = facts.get("rain24")
    if rain24 is None and daily:
        rain24 = _num(daily[0].get("precipitation"))
    if rain24 is not None:
        rain24 = float(rain24)
        if rain24 >= 5:
            lv, tip = "需要带伞", "有较明显降水，出门记得带伞，注意路面湿滑"
        elif rain24 >= 0.5:
            lv, tip = "建议带伞", "可能有零星降水，出门最好带把伞"
        else:
            lv, tip = "不带伞", "今日基本无降水，出门无需带伞"
        out.append({"key": "umbrella", "name": "带伞指数", "level": lv, "tip": tip})

    # 防晒：未来 12 小时最大太阳短波辐射（W/m²）
    rad = facts.get("rad_max")
    if rad is not None:
        rad = float(rad)
        if rad >= 500:
            lv, tip = "强", "紫外线较强，外出建议涂防晒并戴帽子、墨镜"
        elif rad >= 250:
            lv, tip = "中等", "紫外线中等，长时间户外活动可适当防晒"
        else:
            lv, tip = "弱", "紫外线较弱，一般无需特别防晒"
        out.append({"key": "uv", "name": "防晒指数", "level": lv, "tip": tip})

    # 运动：降水、气温、风力
    t = _num(now_d.get("temp"))
    t = float(t) if t is not None else None
    rain6 = facts.get("rain6")
    if rain6 is None:
        rain6 = rain24 if rain24 is not None else 0.0
    rain6 = float(rain6 or 0.0)
    wind_ms = facts.get("wind_max")
    if wind_ms is None and daily:
        wn = _scale_num(daily[0].get("wind_scale"))
        wind_ms = (0.0, 0.3, 1.6, 3.4, 5.5, 8.0, 10.8, 13.9)[wn] if wn is not None and 0 <= wn <= 7 else None
    wind_ms = float(wind_ms) if wind_ms is not None else 0.0
    if rain6 >= 1.0 or wind_ms >= 13.9 or (t is not None and (t <= -12 or t >= 35)):
        lv, tip = "不宜", "天气条件较差，建议取消或缩短户外运动"
    elif rain6 > 0.1 or wind_ms >= 8.0 or (t is not None and (t <= -8 or t >= 31)):
        lv, tip = "较不宜", "有降水、大风或低温，建议改为室内运动"
    elif wind_ms >= 5.5 or (t is not None and (t <= -5 or t >= 28)):
        lv, tip = "较适宜", "可进行适度户外活动，注意防风保暖或避开降水时段。"
    else:
        lv, tip = "适宜", "天气适宜，适合户外运动，运动后注意补水。"
    out.append({"key": "sport", "name": "运动指数", "level": lv, "tip": tip})

    # 洗车：未来 48 小时降水与风力
    rain48 = facts.get("rain48")
    if rain48 is None:
        vals = []
        for dd in daily[:2]:
            vv = _num(dd.get("precipitation"))
            if vv is not None:
                vals.append(float(vv))
        rain48 = sum(vals) if vals else None
    if rain48 is not None:
        rain48 = float(rain48)
        if rain48 >= 1.0:
            lv, tip = "不宜", "未来有降水，洗车后容易白洗，建议等天晴"
        elif rain48 >= 0.1 or wind_ms >= 8.0:
            lv, tip = "较适宜", "可能有零星降水或大风扬尘，洗车效果一般"
        else:
            lv, tip = "适宜", "今明两天天气平稳无雨，非常适合洗车。"
        out.append({"key": "carwash", "name": "洗车指数", "level": lv, "tip": tip})

    return out


def _parse_forecast(raw, now, place_hint="", geo=None):
    """把 /meteo/forecast 的逐时数据拼成与城市天气相同的结构（实况 + 逐日）。"""
    root = _unwrap_json(raw, "hourly")
    if not isinstance(root, dict):
        return None
    h = root.get("hourly")
    if not isinstance(h, dict):
        return None
    times = h.get("time")
    if not isinstance(times, list) or not times:
        return None
    cols = {}
    for k in ("temperature_2m", "apparent_temperature", "relative_humidity_2m",
              "precipitation", "weather_code", "cloud_cover", "pressure_msl",
              "shortwave_radiation", "wind_speed_10m", "wind_direction_10m"):
        cols[k] = h.get(k) if isinstance(h.get(k), list) else []

    def at(key, i):
        arr = cols.get(key) or []
        return arr[i] if 0 <= i < len(arr) else None

    # 当前小时按北京时间（接口 timezone=Asia/Shanghai），不依赖本机时区
    now = now or time.time()
    cur_hour = time.strftime("%Y-%m-%dT%H", time.gmtime(now + 8 * 3600))
    idx = 0
    for i, t in enumerate(times):
        if str(t)[:13] == cur_hour:
            idx = i
            break
    else:
        for i, t in enumerate(times):
            if str(t)[:13] >= cur_hour:
                idx = i
                break
        else:
            idx = len(times) - 1

    loc = root.get("location")
    if isinstance(loc, dict):
        place = _pick_text(loc.get("display_name"), loc.get("name"), loc.get("city"))
    else:
        place = _pick_text(loc)
    place = place or place_hint

    # 经纬度：优先响应里的 location，退回 /cities 解析缓存（算日出日落用）
    lat = _coord(loc.get("latitude")) if isinstance(loc, dict) else None
    lon = _coord(loc.get("longitude")) if isinstance(loc, dict) else None
    if lat is None or lon is None:
        lat = _coord(root.get("latitude")) if lat is None else lat
        lon = _coord(root.get("longitude")) if lon is None else lon
    if (lat is None or lon is None) and isinstance(geo, dict):
        lat = _coord(geo.get("latitude")) if lat is None else lat
        lon = _coord(geo.get("longitude")) if lon is None else lon

    now_d = {
        "text": _code_text(at("weather_code", idx)),
        "temp": _num(at("temperature_2m", idx)),
        "feels_like": _num(at("apparent_temperature", idx)),
        "wind_dir": _wind_dir(at("wind_direction_10m", idx)),
        "wind_scale": _wind_scale(at("wind_speed_10m", idx)),
        "humidity": _num(at("relative_humidity_2m", idx)),
        "pressure": _num(at("pressure_msl", idx)),
        "cloud": _num(at("cloud_cover", idx)),
    }

    groups, order = {}, []
    for i, t in enumerate(times):
        ts = str(t)
        date = ts[:10]
        if len(date) != 10 or len(ts) < 13:
            continue
        if date not in groups:
            groups[date] = {"temps": [], "prec": 0.0, "codes": [], "winds": [], "dirs": []}
            order.append(date)
        g = groups[date]
        tv = _num(at("temperature_2m", i))
        if tv is not None:
            g["temps"].append(float(tv))
        pv = _num(at("precipitation", i))
        if pv is not None:
            g["prec"] += float(pv)
        try:
            hr = int(ts[11:13])
        except ValueError:
            hr = 12
        cv = at("weather_code", i)
        if cv is not None:
            g["codes"].append((hr, cv))
        wv = _num(at("wind_speed_10m", i))
        if wv is not None:
            g["winds"].append(float(wv))
        dv = at("wind_direction_10m", i)
        if dv is not None:
            g["dirs"].append(dv)

    daily = []
    for date in order[:DAYS]:
        g = groups[date]
        if not g["temps"]:
            continue
        pick, rank = None, -1
        for hr, cv in g["codes"]:
            if 6 <= hr <= 21:
                r = _wmo_rank(cv)
                if r > rank:
                    rank, pick = r, cv
        if pick is None and g["codes"]:
            pick = g["codes"][0][1]
        prec = round(g["prec"], 1) if g["prec"] >= 0.05 else 0.0
        sr, ss = _sun_times(date, lat, lon) if (lat is not None and lon is not None) else ("", "")
        daily.append({
            "date": date,
            "text": _code_text(pick),
            "temp_min": _num(min(g["temps"])),
            "temp_max": _num(max(g["temps"])),
            "wind_dir": _wind_dir(g["dirs"][len(g["dirs"]) // 2] if g["dirs"] else None),
            "wind_scale": _wind_scale(max(g["winds"]) if g["winds"] else None),
            "precipitation": prec,
            "sunrise": sr,
            "sunset": ss,
        })

    # 未来 24 小时逐时气温（趋势图用）
    hours = []
    for i in range(idx, min(idx + 24, len(times))):
        v = _num(at("temperature_2m", i))
        ts = str(times[i])
        if v is None or len(ts) < 13:
            continue
        hours.append({"t": ts[:13] + ":00", "v": v})

    # 生活指数所需的事实量（未来 6/24/48 小时降水、12 小时最大辐射与风速）
    rain6 = rain24 = rain48 = 0.0
    rad_max = wind_max = 0.0
    for i in range(idx, min(idx + 48, len(times))):
        d = i - idx
        pv = _num(at("precipitation", i))
        if pv is not None:
            pv = float(pv)
            rain48 += pv
            if d < 24:
                rain24 += pv
            if d < 6:
                rain6 += pv
        if d < 12:
            rv = _num(at("shortwave_radiation", i))
            if rv is not None and float(rv) > rad_max:
                rad_max = float(rv)
            wv = _num(at("wind_speed_10m", i))
            if wv is not None and float(wv) > wind_max:
                wind_max = float(wv)
    facts = {"rain6": round(rain6, 2), "rain24": round(rain24, 2), "rain48": round(rain48, 2),
             "rad_max": round(rad_max, 1), "wind_max": round(wind_max, 1)}
    indices = _calc_indices(now_d, daily, facts)

    if not (place or now_d["text"] or daily):
        return None
    return {"location": place, "now": now_d, "daily": daily, "warnings": [],
            "hourly": hours, "indices": indices}


def _norm_hm(s):
    """时间串只取 HH:MM（ISO 或其他日期前缀都丢掉）。"""
    s = str(s or "").strip()
    m = re.search(r"(\d{1,2}):(\d{2})", s)
    if not m:
        return ""
    return "%02d:%02d" % (int(m.group(1)), int(m.group(2)))


def _parse_hours(raw_h):
    """官方 /weather 的逐时（结构未知，兼容 dict 列式 / list 行式）。"""
    out = []
    if isinstance(raw_h, dict):
        times = raw_h.get("time") or raw_h.get("times") or []
        temps = (raw_h.get("temperature_2m") or raw_h.get("temp")
                 or raw_h.get("temperatures") or raw_h.get("temperature") or [])
        if isinstance(times, list) and isinstance(temps, list):
            for ts, tv in zip(times, temps):
                v = _num(tv)
                if v is None:
                    continue
                out.append({"t": _norm_hour(ts), "v": v})
    elif isinstance(raw_h, list):
        for it in raw_h:
            if not isinstance(it, dict):
                continue
            v = _num(it.get("temp"), it.get("temperature_2m"), it.get("temperature"))
            ts = _pick_text(it.get("time"), it.get("datetime"), it.get("hour"), it.get("t"))
            if v is None or not ts:
                continue
            out.append({"t": _norm_hour(ts), "v": v})
    return out[:72]


def _parse_official_indices(raw):
    """官方生活指数（字段名不固定，尽量取）。"""
    items = raw
    if isinstance(raw, dict):
        items = list(raw.values())
    if not isinstance(items, list):
        return []
    out = []
    for it in items:
        if not isinstance(it, dict):
            continue
        name = _pick_text(it.get("name"), it.get("title"), it.get("type"), it.get("index"))
        level = _pick_text(it.get("level"), it.get("level_name"), it.get("status"),
                           it.get("category"), it.get("value"))
        tip = _pick_text(it.get("tip"), it.get("text"), it.get("desc"),
                         it.get("description"), it.get("advice"), it.get("content"))
        if name or tip:
            out.append({"key": _pick_text(it.get("key"), it.get("code")), "name": name,
                        "level": level, "tip": tip})
    return out


def _parse_weather(raw, geo=None):
    """兼容两种响应信封：裸对象，或 {ok: true, data: {...}}。"""
    if not isinstance(raw, dict):
        return None
    root = raw
    if isinstance(raw.get("data"), dict) and (
            "now" in raw["data"] or "daily" in raw["data"] or "location" in raw["data"]):
        root = raw["data"]
    if not isinstance(root, dict):
        return None

    loc = root.get("location")
    if isinstance(loc, dict):
        place = _pick_text(loc.get("display_name"), loc.get("name"), loc.get("city"))
    else:
        place = _pick_text(loc)

    lat = _coord(loc.get("latitude")) if isinstance(loc, dict) else None
    lon = _coord(loc.get("longitude")) if isinstance(loc, dict) else None
    if lat is None or lon is None:
        lat = _coord(root.get("latitude")) if lat is None else lat
        lon = _coord(root.get("longitude")) if lon is None else lon
    if (lat is None or lon is None) and isinstance(geo, dict):
        lat = _coord(geo.get("latitude")) if lat is None else lat
        lon = _coord(geo.get("longitude")) if lon is None else lon

    n = root.get("now")
    if not isinstance(n, dict):
        n = {}
    now = {
        "text": _pick_text(n.get("text"), n.get("weather"), n.get("condition")),
        "temp": _num(n.get("temp"), n.get("temperature")),
        "feels_like": _num(n.get("feels_like"), n.get("feelsLike")),
        "wind_dir": _pick_text(n.get("wind_dir"), n.get("windDir")),
        "wind_scale": _pick_text(n.get("wind_scale"), n.get("windScale")),
        "humidity": _num(n.get("humidity")),
        "pressure": _num(n.get("pressure"), n.get("pressure_msl"), n.get("air_pressure")),
        "cloud": _num(n.get("cloud"), n.get("cloud_cover"), n.get("cloudCover")),
    }

    daily = []
    for d in (root.get("daily") or []):
        if not isinstance(d, dict):
            continue
        date = _pick_text(d.get("date"), d.get("fxDate"))
        sr = _norm_hm(_pick_text(d.get("sunrise"), d.get("sunRise")))
        ss = _norm_hm(_pick_text(d.get("sunset"), d.get("sunSet")))
        if (not sr or not ss) and date and lat is not None and lon is not None:
            c_sr, c_ss = _sun_times(date, lat, lon)
            sr, ss = sr or c_sr, ss or c_ss
        daily.append({
            "date": date,
            "text": _pick_text(d.get("text"), d.get("text_day"), d.get("weather")),
            "temp_min": _num(d.get("temp_min"), d.get("tempMin")),
            "temp_max": _num(d.get("temp_max"), d.get("tempMax")),
            "wind_dir": _pick_text(d.get("wind_dir"), d.get("windDir")),
            "wind_scale": _pick_text(d.get("wind_scale_max"), d.get("wind_scale"), d.get("windScale")),
            "precipitation": _num(d.get("precipitation"), d.get("precip")),
            "sunrise": sr,
            "sunset": ss,
        })
        if len(daily) >= DAYS:
            break

    raw_warns = root.get("warnings")
    if not isinstance(raw_warns, list):
        raw_warns = root.get("alerts") if isinstance(root.get("alerts"), list) else []
    warns = _parse_warns_list(raw_warns)

    hours = []
    for key in ("hourly", "hours", "hourly_forecast"):
        if root.get(key):
            hours = _parse_hours(root.get(key))
            if hours:
                break

    indices = []
    for key in ("lifestyle", "indices", "living", "life_indices", "life_index"):
        if root.get(key):
            indices = _parse_official_indices(root.get(key))
            if indices:
                break
    if not indices:
        indices = _calc_indices(now, daily, None)

    return {"location": place, "now": now, "daily": daily, "warnings": warns,
            "hourly": hours, "indices": indices}


# ---------------------------------------------------------------------------
# 抓取
# ---------------------------------------------------------------------------
def _empty_payload(old, state, error, now, city):
    """失败时：保留上一次成功的数据（last_ok 时间），页面据此标「数据过期」。"""
    keep = bool(old.get("ok"))
    return {
        "ts": (old.get("ts") or 0) if keep else 0,
        "last_try": now,
        "ok": False,
        "state": state,
        "error": error,
        "city": city,
        "location": old.get("location") if keep else "",
        "now": old.get("now") if keep else {},
        "daily": old.get("daily") if keep else [],
        "warnings": old.get("warnings") if keep else [],
        "hourly": old.get("hourly") if keep else [],
        "indices": old.get("indices") if keep else [],
        "last_ok": (old.get("ts") or 0) if keep else 0,
        "source": (old.get("source") or "") if keep else "",
    }


def _weather_url(base_url, loc_params):
    params = dict(loc_params)
    params.update({"days": str(DAYS), "hours": "24",
                   "model": MODEL, "timezone": "Asia/Shanghai"})
    return base_url + "/api/v1/meteo/weather?" + urllib.parse.urlencode(params)


def _fetch_weather(c, geo, old, now):
    """先按 adcode 精确查；5xx 自动重试（换 city 兜底一次），免得一次抖动就空白。"""
    plans = []
    if geo and geo.get("adcode"):
        plans.append({"adcode": geo["adcode"]})
        plans.append({"city": c["city"]})
    else:
        plans = [{"city": c["city"]}, {"city": c["city"]}]   # 没解析出 adcode：同参数再试一次

    r = None
    for i, loc in enumerate(plans):
        r = _http_json(_weather_url(c["base_url"], loc), c["token"])
        if r["ok"]:
            return r
        if r.get("status") not in (500, 502, 503, 504):
            return r
        if i + 1 < len(plans):
            time.sleep(0.6)
    return r


def _fetch_forecast(c, geo, now):
    """降级方案：/meteo/forecast 逐时（ECMWF）自己拼实况 + 逐日，再补一次预警接口。"""
    params = {"city": c["city"]}
    if geo and geo.get("adcode"):
        params = {"adcode": geo["adcode"]}
    params.update({
        "forecast_days": str(DAYS),
        "timezone": "Asia/Shanghai",
        "hourly": "temperature_2m,apparent_temperature,relative_humidity_2m,"
                  "precipitation,weather_code,cloud_cover,pressure_msl,"
                  "shortwave_radiation,wind_speed_10m,wind_direction_10m",
    })
    url = c["base_url"] + "/api/v1/meteo/forecast?" + urllib.parse.urlencode(params)
    r = _http_json(url, c["token"], timeout=15)
    if not r["ok"]:
        return None, r
    p = _parse_forecast(r["data"], now, (geo or {}).get("display_name") or c["city"], geo)
    if not p:
        return None, {"state": "error", "error": "预报接口返回格式不认识"}
    p["warnings"] = _fetch_warnings(c, geo)
    return p, None


def _fetch_warnings(c, geo):
    params = {"limit": "20"}
    if geo and geo.get("adcode"):
        params["adcode"] = geo["adcode"]
    else:
        params["city"] = c["city"]
    url = c["base_url"] + "/api/v1/meteo/warnings?" + urllib.parse.urlencode(params)
    r = _http_json(url, c["token"], timeout=8)
    if not r["ok"]:
        return []
    d = _unwrap_json(r.get("data"), "warnings")
    if not isinstance(d, dict):
        return []
    return _parse_warns_list(d.get("warnings"))


def refresh(cfg, now=None, min_interval=0):
    """请求一次天气并写缓存。min_interval>0 时，拿到锁后再确认一次是否还没到点。"""
    c = norm_conf(cfg)
    now = now or time.time()

    with _MEM_LOCK:
        fd = None
        locked, fd = _try_lock()
        if not locked:
            # 另一个进程（守护进程 / 页面）正在拉，直接复用缓存
            return read_cache()
        try:
            old = read_cache()
            try:
                last_try = float(old.get("last_try") or 0)
            except (TypeError, ValueError):
                last_try = 0.0
            if min_interval and old and now - last_try < min_interval:
                return old

            if not c["enabled"]:
                out = _empty_payload(old, "off", "", now, c["city"])
                out["ts"] = old.get("ts") or 0
                out["last_ok"] = old.get("ts") or 0
                out["state"] = "off"
                write_cache(out)
                return out
            if not c["token"]:
                out = _empty_payload(old, "no_token", "还没填晴川观象 Token", now, c["city"])
                write_cache(out)
                return out
            if not c["city"]:
                out = _empty_payload(old, "no_city", "还没填城市", now, c["city"])
                write_cache(out)
                return out

            geo = _resolve_city(c["base_url"], c["city"], now)
            r = _fetch_weather(c, geo, old, now)

            p, source = None, "weather"
            if r["ok"]:
                p = _parse_weather(r["data"], geo)
                if not (p and (p["location"] or p["now"]["text"] or p["daily"])):
                    p = None
                err_state, err_msg = "error", "接口返回格式不认识"
            else:
                err_state = r.get("state") or "error"
                err_msg = r.get("error") or "获取天气失败"

            # 城市天气接口 5xx（目前服务端常挂）：自动降级到数值预报逐时接口，
            # 拼出同样的实况 + 7 天结构；预警单独从 /warnings 补。
            if p is None and (r["ok"] or r.get("status") in (500, 502, 503, 504)):
                fp, ferr = _fetch_forecast(c, geo, now)
                if fp:
                    p, source = fp, "forecast"
                elif r["ok"] and ferr:
                    err_state = ferr.get("state") or "error"
                    err_msg = ferr.get("error") or err_msg

            if p is None:
                out = _empty_payload(old, err_state, err_msg, now, c["city"])
                write_cache(out)
                return out

            out = {
                "ts": now, "last_try": now, "ok": True, "state": "ok", "error": "",
                "city": c["city"], "location": p["location"] or c["city"],
                "now": p["now"], "daily": p["daily"], "warnings": p["warnings"],
                "hourly": p.get("hourly") or [], "indices": p.get("indices") or [],
                "last_ok": now, "source": source,
            }
            write_cache(out)
            return out
        finally:
            _unlock(fd)


def refresh_if_due(cfg, now=None, force=False):
    """到点（或 force）才请求；没配置/未启用直接返回缓存。"""
    c = norm_conf(cfg)
    now = now or time.time()
    if not (c["enabled"] and c["token"] and c["city"]):
        return read_cache()
    cache = read_cache()
    try:
        last = float(cache.get("last_try") or 0)
    except (TypeError, ValueError):
        last = 0.0
    # 成功按 10 分钟刷新；失败（500/超时）2 分钟后就再试，不干等 10 分钟
    interval = TTL if cache.get("ok") else RETRY_FAIL
    if force or not cache or now - last >= interval:
        return refresh(cfg, now, min_interval=(0 if force else interval))
    return cache


def api_status(cfg, force=False, now=None):
    """给页面 /api/weather 用的结构。ok 恒 True，状态看 state / error。"""
    c = norm_conf(cfg)
    now = now or time.time()
    if force and c["configured"]:
        cache = refresh(cfg, now)
    else:
        cache = refresh_if_due(cfg, now)
    if not isinstance(cache, dict):
        cache = {}

    state, error = "off", ""
    if not c["enabled"]:
        state = "off"
    elif not c["token"]:
        state, error = "no_token", "还没填晴川观象 Token"
    elif not c["city"]:
        state, error = "no_city", "还没填城市"
    elif cache.get("ok"):
        state = "ok"
    elif cache.get("state") and cache.get("state") != "off":
        state = cache.get("state")
        error = cache.get("error") or ""
    else:
        state, error = "pending", "还没拉到数据，稍等片刻"

    has_data = bool(cache.get("ok") or cache.get("last_ok"))
    ts = float(cache.get("ts") or 0) if has_data else 0.0
    age = int(now - ts) if ts else -1
    stale = bool(ts and age > TTL * 2)
    err_show = ""
    if state != "ok":
        err_show = error or cache.get("error") or ""

    return {
        "ok": True,
        "enabled": c["enabled"],
        "configured": c["configured"],
        "state": state,
        "error": err_show,
        "city": c["city"],
        "location": (cache.get("location") or "") if has_data else "",
        "now": (cache.get("now") or {}) if has_data else {},
        "daily": (cache.get("daily") or []) if has_data else [],
        "warnings": (cache.get("warnings") or []) if has_data else [],
        "hourly": (cache.get("hourly") or []) if has_data else [],
        "indices": (cache.get("indices") or []) if has_data else [],
        "source": (cache.get("source") or "") if has_data else "",
        "updated": ts,
        "age": age,
        "stale": stale,
        "ttl": TTL,
    }
