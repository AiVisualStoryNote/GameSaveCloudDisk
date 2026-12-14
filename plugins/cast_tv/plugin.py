# -*- coding: utf-8 -*-
"""投屏 TV 插件 —— 宿主动作钩子 + 控制点队列播放。

宿主通过 ``POST /api/plugins/cast_tv/action/<name>`` 转发到 ``action_<name>``：

  action_scan     SSDP 扫描局域网电视 / 盒子
  action_play     启动局域网媒体服务并投屏（可带整张播放队列）
  action_status   查询投屏状态（电视 AVTransport 状态 + 当前设备 + 当前集 + 媒体服务存活）
  action_stop     退出投屏（显式标记 + 断岗后台线程 + 释放媒体服务）
  action_next     手动切到下一集（供对话框「下一集」按钮）
  action_prev     手动切到上一集（供对话框「上一集」按钮）

DLNA 标准里「播放列表 / 自动切下一集」是**控制点**的职责，电视只负责播单集。
本插件即控制点：后端维护队列 + 后台线程每 2 秒用 GetPositionInfo 轮询进度，
判定本集播完后按宿主的播放模式（list / loop_list / loop_one）自动 SetAVTransportURI
下一集。事件订阅（LastChange）与 SetNextAVTransportURI 在真实设备上常失效 /
可选，故不依赖。

**STOPPED 的二义性（重要）**：电视「自然播完本集」和「用户按返回/停止退出」
在 AVTransport 上都表现为 STOPPED / NO_MEDIA_PRESENT，不能一见到 STOPPED 就切集，
否则用户明明已退出电视端，控制点仍会把下一集重新推上去。本插件改为：
只有观察到「进度到片尾」的正面证据（near_end，或最近 8 秒内曾到片尾）才切集；
孤立的 STOPPED / 长时间读不到进度一律视为「电视端已退出」并收尾，不再推流。
另外用 stop_requested + generation 双重闸门保证「退出投屏」不会被在途的
watch 线程竞态推翻。

队列来源：由插件 ui.js 从 ctx.app.dlgPlayer（宿主 Vue 实例，宿主已通过
ctx.app 传入）读取 list / playMode / current，构造纯数据队列传给 action_play。
插件不访问网盘 Cookie、不读写 save_proj，全程只走宿主的 loopback 流地址。
"""
from __future__ import annotations

import importlib.util
import threading
import time
from pathlib import Path

# 插件由宿主用 importlib 按文件路径加载，sys.path 只在加载期间包含插件目录。
# 这里显式按绝对路径加载同目录辅助模块，保证任何加载方式都能 import。
_HERE = Path(__file__).resolve().parent


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(f"_gscd_casttv_{name}", str(_HERE / filename))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载插件模块 {filename}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


dlna = _load("dlna", "dlna.py")
media_server = _load("media_server", "media_server.py")

PLUGIN_VERSION = "1.63.2"

# 本集结束判定：距离片尾 <= END_TOLERANCE 秒即认为播完（兼容电视 RelTime 精度）
END_TOLERANCE = 2.5
# 轮询间隔（秒）：行业实践 2~3 秒，过密会卡住真实硬件渲染器
WATCH_INTERVAL = 2.0
# 自然播完证据的有效期：见过片尾后，电视在 8 秒内转 STOPPED 仍算自然播完
# （部分电视 EOF 时先把 RelTime 归零再报 STOPPED，2 秒轮询可能刚好错过片尾那一帧）。
END_EVIDENCE_TTL = 8.0
# 切集后的保护期：期间 STOPPED 只视为缓冲/切换中，不判为「用户已退出」
SWITCH_GRACE = 8.0
# 连续读不到状态（SOAP 失败 / 电视关机）多少轮后判定连接中断
LOST_TICKS = 4

_LOCK = threading.RLock()
_SESSION: dict = {
    # 单集会话字段
    "id": "", "device": None, "server": None,
    "media_url": "", "title": "", "started_at": 0.0,
    "last_error": "",
    # 队列播放字段
    "queue": [],            # [{src_url, name, title, exists}]，已过滤 exists===false
    "play_mode": "list",    # list | loop_list | loop_one
    "index": 0,             # 当前队列下标
    "origin": "",           # 页面 origin（切集重建媒体服务要用）
    "watch_thread": None,   # 后台结束检测线程
    "watch_stop": None,     # threading.Event，停止检测线程
    "end_at": 0.0,          # 本集预计结束时间戳（本地计时兜底）
    # 退出 / 竞态防护字段
    "stop_requested": False,  # 用户显式退出投屏；watch 见此一律不再推流
    "generation": 0,          # 会话代际，play / stop 都会 +1，在途 watch 代际不符即退出
    "near_end_at": 0.0,       # 最近一次观察到进度到片尾的时间戳
    "peak_rel": -1.0,         # 本集观察到的最大 RelTime（片尾证据兜底）
    "switching_until": 0.0,   # 切集保护期截止时间戳
    "lost_ticks": 0,          # 连续读不到电视状态的轮数
    "stopped_since": 0.0,     # 电视首次报告 STOPPED 的时间戳（status 兜底收尾用）
}

# 会话结束后 _SESSION 会被清空，用独立变量把最近一次结束原因留给 status 回报前端
_LAST_END_REASON = ""


def capabilities() -> dict:
    return {
        "protocol": "DLNA / UPnP AV (MediaRenderer)",
        "actions": ["scan", "play", "status", "stop", "next", "prev"],
        "version": PLUGIN_VERSION,
        "note": "只投送视频本身，不参与任何画质增强；控制点维护队列并自动切集",
    }


def action_scan(body: dict | None = None) -> dict:
    """扫描局域网 MediaRenderer；body.target_ip 可指定手动 IP 兜底。"""
    body = body or {}
    target = str(body.get("target_ip") or "").strip()
    try:
        devices, local_ip = dlna.scan(timeout=6.0, target_ip=target)
    except Exception as exc:
        return {"ok": False, "error": f"扫描失败：{exc}", "devices": []}
    if target and not devices:
        return {"ok": False, "error": f"在 {target} 上未发现支持 DLNA 的电视 / 盒子，请确认其投屏开关已开启且未连接访客 WiFi", "devices": []}
    return {
        "ok": True,
        "devices": [
            {
                "udn": d["udn"], "name": d["name"], "model": d["model"],
                "manufacturer": d["manufacturer"], "ip": d["ip"],
                "is_tv": d["is_tv"], "location": d["location"],
                "avt_control": d["avt_control"],
            }
            for d in devices
        ],
        "local_ip": local_ip,
        "count": len(devices),
    }


def _normalize_queue(raw) -> list[dict]:
    """把前端传来的队列清洗成纯数据，剔除文件已丢失 / 地址非法的条目。"""
    out: list[dict] = []
    if not isinstance(raw, list):
        return out
    for item in raw:
        if not isinstance(item, dict):
            continue
        src = str(item.get("src_url") or "")
        if item.get("exists") is False:
            continue
        if not src.startswith("/") or "//" in src or ".." in src:
            continue
        name = str(item.get("name") or "")
        out.append({
            "src_url": src,
            "name": name,
            "title": str(item.get("title") or name or "DLVPlayer 投屏"),
        })
    return out


def _stop_watch_locked() -> None:
    ev = _SESSION.get("watch_stop")
    if ev is not None:
        try:
            ev.set()
        except Exception:
            pass
    th = _SESSION.get("watch_thread")
    _SESSION["watch_stop"] = None
    _SESSION["watch_thread"] = None
    if th and th is not threading.current_thread():
        try:
            th.join(timeout=2.5)
        except Exception:
            pass


def _stop_locked() -> dict:
    _stop_watch_locked()
    srv = _SESSION.get("server")
    if srv is not None:
        try:
            srv.stop()
        except Exception:
            pass
    _SESSION.update({
        "id": "", "device": None, "server": None,
        "media_url": "", "title": "", "started_at": 0.0,
        "last_error": "", "queue": [], "index": 0, "origin": "",
        "end_at": 0.0, "play_mode": "list",
        # 代际 +1：任何还在途的 watch 线程代际立刻失效，不可能把旧队列再推上去。
        "generation": int(_SESSION.get("generation") or 0) + 1,
        "stop_requested": False, "near_end_at": 0.0, "peak_rel": -1.0,
        "switching_until": 0.0, "lost_ticks": 0, "stopped_since": 0.0,
    })
    return {"ok": True}


def _play_item_locked(item: dict, device: dict, origin: str) -> tuple[dict, str]:
    """切到指定条目（调用方必须持有 _LOCK）。返回 (结果字典, transport)。

    每集重建一个短生命周期媒体服务：token 与端口都换新，避免电视复用旧 URL 缓存。
    """
    src_url = str(item.get("src_url") or "")
    if not src_url.startswith("/") or "//" in src_url or ".." in src_url:
        return {"ok": False, "error": "媒体源路径非法"}, ""
    name = str(item.get("name") or "")
    title = str(item.get("title") or name or "DLVPlayer 投屏")
    mime = dlna.mime_of(name)

    old = _SESSION.get("server")
    if old is not None:
        try:
            old.stop()
        except Exception:
            pass
        _SESSION["server"] = None

    try:
        # 本机网卡 IP：既用于 bind，也用于确认「页面 origin 来自本机」。
        # 手机 / 平板用局域网地址打开页面时 origin 就是其中之一，因此能正常投屏；
        # 上游仍被归一化成 127.0.0.1（见 media_server._safe_upstream）。
        self_hosts = dlna.local_ips()
        bind_ip = dlna.ip_toward(str(device.get("ip") or "")) or (self_hosts or [""])[0]
        srv = media_server.CastMediaServer(bind_ip, origin, src_url, mime,
                                           self_hosts=self_hosts)
        media_url = srv.start()
    except Exception as exc:
        # 只有真正的网络/绑定失败才提示防火墙；来源校验失败时异常本身已说明怎么处理
        hint = "请检查网络与本机防火墙。" if isinstance(exc, OSError) else ""
        return {"ok": False, "error": f"启动局域网媒体服务失败：{exc}{hint}"}, ""

    meta = dlna.didl_metadata(title, mime, media_url)
    control = str(device.get("avt_control") or "")
    status, resp = dlna.soap(control, "AVTransport", "SetAVTransportURI",
                             {"InstanceID": "0", "CurrentURI": media_url, "CurrentURIMetaData": meta})
    if status != 200:
        try:
            srv.stop()
        except Exception:
            pass
        detail = resp.get("errorDescription") or resp.get("error") or f"HTTP {status}"
        return {"ok": False, "error": f"电视拒绝播放地址：{detail}"}, ""

    status, resp = dlna.soap(control, "AVTransport", "Play", {"InstanceID": "0", "Speed": "1"})
    if status != 200:
        try:
            srv.stop()
        except Exception:
            pass
        detail = resp.get("errorDescription") or resp.get("error") or f"HTTP {status}"
        return {"ok": False, "error": f"电视播放失败：{detail}"}, ""

    # 轮询确认真正进入 PLAYING（至多 6 秒），但超时不判失败——
    # 有些电视 SetURI 后要先缓冲，稍后 status 会补上真实状态。
    transport = "TRANSITIONING"
    deadline = time.monotonic() + 6.0
    while time.monotonic() < deadline:
        st, info = dlna.soap(control, "AVTransport", "GetTransportInfo",
                             {"InstanceID": "0"}, timeout=3.0)
        if st == 200 and info.get("CurrentTransportState"):
            transport = info["CurrentTransportState"]
            if transport == "PLAYING":
                break
        time.sleep(0.6)

    now = time.time()
    _SESSION.update({
        "server": srv, "media_url": media_url, "title": title,
        "started_at": now, "last_error": "",
        "end_at": now + 600,  # 初值，收到 TrackDuration 后会刷新
        # 每集都是全新的播完证据：切集后 STOPPED 先当缓冲，不立刻判为退出。
        "near_end_at": 0.0, "peak_rel": -1.0,
        "switching_until": now + SWITCH_GRACE,
        "lost_ticks": 0, "stopped_since": 0.0,
    })
    return {"ok": True, "title": title, "media_url": media_url}, transport


def _start_watch_locked() -> None:
    """启动后台「本集播完」检测线程。"""
    _stop_watch_locked()
    ev = threading.Event()
    th = threading.Thread(target=_watch_loop, args=(ev,), name="gscd-casttv-watch", daemon=True)
    _SESSION["watch_stop"] = ev
    _SESSION["watch_thread"] = th
    th.start()


def _advance_locked(direction: int) -> dict:
    """按播放模式切换到 上一集/下一集（direction: 1=next, -1=prev）。供自动与手动共用。"""
    queue = _SESSION.get("queue") or []
    if not queue:
        return {"ok": False, "error": "当前没有投屏队列"}
    idx = int(_SESSION.get("index") or 0)
    mode = _SESSION.get("play_mode") or "list"
    nxt = _next_index(idx, direction, mode, len(queue))
    if nxt is None:
        return {"ok": False, "error": "已是列表最后一集（列表播放模式不循环）", "at_end": True}
    res, transport = _play_item_locked(queue[nxt], _SESSION.get("device") or {},
                                       _SESSION.get("origin") or "")
    if not res.get("ok"):
        _SESSION["last_error"] = res.get("error", "")
        return res
    _SESSION["index"] = nxt
    return {"ok": True, "index": nxt, "title": res.get("title", ""),
            "count": len(queue), "transport": transport}


def _next_index(cur: int, direction: int, mode: str, total: int) -> int | None:
    """计算下一集下标。与本地播放器 playerNext/playerPrev 语义一致：
    - loop_one：原地不动（由调用方用 SetURI 重播当前集）；
    - loop_list：首尾相接循环；
    - list：到头/到尾即停。
    """
    if total <= 0:
        return None
    if direction > 0:
        if cur + 1 < total:
            return cur + 1
        if mode == "loop_list":
            return 0
        return None
    if cur - 1 >= 0:
        return cur - 1
    if mode == "loop_list":
        return total - 1
    return None


def _watch_loop(stop_ev: threading.Event) -> None:
    """后台检测：只有拿到「进度到片尾」的正面证据才自动切集。

    电视 AVTransport 的 STOPPED 同时表示「本集自然播完」和「用户按返回/停止退出」，
    单凭状态无法区分。这里把 near_end（或最近 8 秒内的片尾证据）当作自然播完，
    孤立 STOPPED / 长时间读不到进度一律收尾退出，绝不把下一集重新推上去。
    """
    global _LAST_END_REASON
    lost_ticks = 0
    while not stop_ev.is_set():
        stop_ev.wait(WATCH_INTERVAL)
        if stop_ev.is_set():
            return
        with _LOCK:
            if not _SESSION.get("id") or _SESSION.get("stop_requested"):
                return
            gen = int(_SESSION.get("generation") or 0)
            device = _SESSION.get("device") or {}
            control = str(device.get("avt_control") or "")
            queue = _SESSION.get("queue") or []
            idx = int(_SESSION.get("index") or 0)
            mode = _SESSION.get("play_mode") or "list"
            end_at = float(_SESSION.get("end_at") or 0)
            near_at = float(_SESSION.get("near_end_at") or 0)
            switching_until = float(_SESSION.get("switching_until") or 0)
        if not control or not queue:
            continue
        # 切集保护期内不判定（电视可能还在缓冲，STOPPED 是过渡态）
        if time.time() < switching_until:
            continue

        pos = dlna.position(control)
        rel, dur, state = pos["rel"], pos["duration"], pos["state"]
        now = time.time()

        with _LOCK:
            if not _SESSION.get("id") or _SESSION.get("stop_requested") or stop_ev.is_set():
                return
            if int(_SESSION.get("generation") or 0) != gen:
                return  # 期间发生过 play/stop，本线程已作废
            if dur > 0 and rel >= 0:
                _SESSION["end_at"] = now + max(0.0, dur - rel)
            if rel > float(_SESSION.get("peak_rel") or -1):
                _SESSION["peak_rel"] = rel
            peak = float(_SESSION.get("peak_rel") or -1)
            near_at = float(_SESSION.get("near_end_at") or 0)

        near_end = dur > 0 and rel >= max(0.0, dur - END_TOLERANCE)
        if near_end:
            with _LOCK:
                _SESSION["near_end_at"] = now
                near_at = now

        stopped = state in ("STOPPED", "NO_MEDIA_PRESENT")
        # SOAP 读失败 / 电视关机：state 为空且 rel 无效
        lost = (not state and rel < 0)
        lost_ticks = lost_ticks + 1 if lost else 0
        with _LOCK:
            if int(_SESSION.get("generation") or 0) != gen:
                return
            _SESSION["lost_ticks"] = lost_ticks

        # 自然播完的正面证据：本轮到片尾，或最近 END_EVIDENCE_TTL 秒内到过片尾，
        # 或观测到的峰值进度已贴近片尾（电视在 EOF 把 RelTime 直接归零的情况）。
        recent_end = (now - near_at <= END_EVIDENCE_TTL) or (
            dur > 0 and peak >= max(0.0, dur - END_EVIDENCE_TTL))

        if near_end or (stopped and recent_end):
            decision = "advance"
        elif stopped or lost_ticks >= LOST_TICKS:
            decision = "ended"
        elif (now > end_at + 2.0 and state not in ("PLAYING", "PAUSED_PLAYBACK")
              and recent_end):
            # 本地计时兜底也必须有片尾证据，否则「用户退出」会被误判成播完
            decision = "advance"
        else:
            decision = "skip"

        if decision == "ended":
            reason = "电视端已退出播放" if stopped else "与电视的连接已中断"
            with _LOCK:
                if not _SESSION.get("id") or stop_ev.is_set():
                    return
                if int(_SESSION.get("generation") or 0) != gen:
                    return
                _LAST_END_REASON = reason
                _stop_locked()
            return

        if decision == "skip":
            continue

        # 到这里才真正执行自动切集（切集前最后一次校验停止标记与代际）
        with _LOCK:
            if (not _SESSION.get("id") or _SESSION.get("stop_requested")
                    or stop_ev.is_set()):
                return
            if int(_SESSION.get("generation") or 0) != gen:
                return
            if mode == "loop_one":
                # 单视频循环：重新 SetURI 同一集（不 stop 会话，索引不变）
                res, transport = _play_item_locked(queue[idx], device,
                                                   _SESSION.get("origin") or "")
                if res.get("ok"):
                    res["index"] = idx
                    res["count"] = len(queue)
                    res["transport"] = transport
                else:
                    _SESSION["last_error"] = res.get("error", "")
            else:
                res = _advance_locked(1)
                if res.get("at_end"):
                    # 列表播放播到最后一集：电视已自然播完，完整收尾并让
                    # status 回报 active=False，否则前端会永远停在「投屏中」。
                    _LAST_END_REASON = "列表已播完最后一集"
                    _stop_locked()
                    return
        if stop_ev.is_set():
            return
        lost_ticks = 0


def action_play(body: dict | None = None) -> dict:
    """投屏。

    body 字段（由插件 ui.js 从宿主播放器上下文组装）：
      device              action_scan 返回的设备对象（需含 ip / avt_control）
      origin              页面 origin：桌面为 http://127.0.0.1:8765，
                          手机 / 平板为 http://192.168.x.x:8765（同样支持，上游自动归一化到回环）
      src_url / name / title   当前视频（兼容旧调用 / 单集投屏）
      queue               可选：整张播放队列 [{src_url,name,title,exists}]
      play_mode           可选：list | loop_list | loop_one（默认 list）
      start_index         可选：从队列第几集开始（默认 0）
    """
    body = body or {}
    device = body.get("device")
    if not isinstance(device, dict) or not device.get("ip") or not device.get("avt_control"):
        return {"ok": False, "error": "请先选择一台电视 / 盒子"}
    origin = str(body.get("origin") or "")

    queue = _normalize_queue(body.get("queue"))
    single = {
        "src_url": str(body.get("src_url") or ""),
        "name": str(body.get("name") or ""),
        "title": str(body.get("title") or ""),
    }
    if not queue:
        if not single["src_url"].startswith("/") or "//" in single["src_url"] or ".." in single["src_url"]:
            return {"ok": False, "error": "当前没有可投屏的视频，请先在播放器中打开一个视频"}
        single["title"] = single["title"] or single["name"] or "DLVPlayer 投屏"
        queue = [single]

    mode = str(body.get("play_mode") or "list")
    if mode not in ("list", "loop_list", "loop_one"):
        mode = "list"
    try:
        start = int(body.get("start_index") or 0)
    except (TypeError, ValueError):
        start = 0
    start = max(0, min(start, len(queue) - 1))

    global _LAST_END_REASON
    session_id = f"cast-{int(time.time() * 1000)}"
    with _LOCK:
        _LAST_END_REASON = ""
        _stop_locked()
        _SESSION.update({
            "id": session_id, "device": device, "origin": origin,
            "queue": queue, "play_mode": mode, "index": start,
        })
        res, transport = _play_item_locked(queue[start], device, origin)
        if not res.get("ok"):
            _stop_locked()
            return res
        _start_watch_locked()
        warning = "" if transport == "PLAYING" else "电视尚未进入播放状态，请稍候或在电视上确认"
        _SESSION["last_error"] = warning
        return {
            "ok": True, "session_id": session_id,
            "device_name": device.get("name") or device.get("ip"),
            "transport": transport, "media_url": _SESSION.get("media_url", ""),
            "index": start, "count": len(queue), "title": res.get("title", ""),
            "play_mode": mode, "warning": warning,
        }


def action_status(body: dict | None = None) -> dict:
    """查询当前投屏会话，供对话框再次打开时显示「已连接设备 + 退出投屏」。

    返回字段在原有基础上新增 ``device``（完整设备对象，含 udn / ip /
    avt_control）与 ``session_id``，前端据此高亮当前设备、提供退出按钮。
    """
    global _LAST_END_REASON
    with _LOCK:
        if not _SESSION.get("id"):
            return {"ok": True, "active": False,
                    "reason": _LAST_END_REASON or None,
                    "session_id": "", "device": None}
        device = dict(_SESSION.get("device") or {})
        srv = _SESSION.get("server")
        alive = bool(srv and srv.media_url)
        state, detail = "UNKNOWN", {}
        if device.get("avt_control"):
            st, detail = dlna.soap(str(device["avt_control"]), "AVTransport", "GetTransportInfo",
                                   {"InstanceID": "0"}, timeout=3.0)
            if st == 200:
                state = detail.get("CurrentTransportState") or "UNKNOWN"
        pos = dlna.position(str(device.get("avt_control") or "")) if device.get("avt_control") else {}
        queue = _SESSION.get("queue") or []
        now = time.time()
        started_at = float(_SESSION.get("started_at") or 0)
        near_at = float(_SESSION.get("near_end_at") or 0)
        # 切集保护期内 STOPPED 是过渡态，不能判为「用户退出」
        switching = now < float(_SESSION.get("switching_until") or 0) or (
            now - started_at < SWITCH_GRACE)
        peak = float(_SESSION.get("peak_rel") or -1)
        pos_dur = float(pos.get("duration") or -1)
        recent_end = (now - near_at <= END_EVIDENCE_TTL) or (
            pos_dur > 0 and peak >= max(0.0, pos_dur - END_EVIDENCE_TTL))

        if not alive:
            _LAST_END_REASON = "媒体服务已结束"
            _stop_locked()
            return {"ok": True, "active": False, "reason": _LAST_END_REASON,
                    "session_id": "", "device": device}
        # 电视端退出的判定权交给 watch 线程（2 秒一轮，且掌握完整片尾证据）。
        # status 每 2.5 秒被前端调用，若在这里一见到 STOPPED 就收尾，会抢在
        # 自动切集之前掐断会话。这里只做长时间 STOPPED 的兜底（12 秒）。
        if state in ("STOPPED", "NO_MEDIA_PRESENT") and not switching:
            since = float(_SESSION.get("stopped_since") or 0)
            if not since:
                _SESSION["stopped_since"] = now
            elif now - since > 12.0 and not recent_end:
                _LAST_END_REASON = "电视端已退出播放"
                _stop_locked()
                return {"ok": True, "active": False, "reason": _LAST_END_REASON,
                        "session_id": "", "device": device}
        else:
            _SESSION["stopped_since"] = 0.0

        base = {
            "active": True, "state": state,
            "device_name": device.get("name") or device.get("ip"),
            "device": device,
            "session_id": _SESSION.get("id", ""),
            "title": _SESSION.get("title", ""),
            "warning": _SESSION.get("last_error", ""),
            "index": int(_SESSION.get("index") or 0), "count": len(queue),
            "play_mode": _SESSION.get("play_mode") or "list",
            "rel": pos.get("rel", -1.0), "duration": pos.get("duration", -1.0),
        }
        return {"ok": True, **base}


def action_next(body: dict | None = None) -> dict:
    with _LOCK:
        return _advance_locked(1)


def action_prev(body: dict | None = None) -> dict:
    with _LOCK:
        return _advance_locked(-1)


def action_stop(body: dict | None = None) -> dict:
    """退出投屏：先立停止标记、断开后台检测线程，再通知电视 Stop。

    顺序很关键——必须先让 watch 线程失效并让会话代际 +1，之后才下发 Stop，
    否则电视进入 STOPPED 的瞬间可能被在途的 watch 线程当成「本集播完」，
    把下一集重新推上去（用户看到的「已退出却又自动投了一个视频」）。
    """
    global _LAST_END_REASON
    with _LOCK:
        device = dict(_SESSION.get("device") or {})
        had_session = bool(_SESSION.get("id"))
        _LAST_END_REASON = "已退出投屏" if had_session else (_LAST_END_REASON or "未投屏")
        _SESSION["stop_requested"] = True
        _SESSION["generation"] = int(_SESSION.get("generation") or 0) + 1
        _stop_watch_locked()          # 先断岗：即使 SOAP 卡住也不会再切集
        if device.get("avt_control"):
            try:
                dlna.soap(str(device["avt_control"]), "AVTransport", "Stop",
                          {"InstanceID": "0"}, timeout=3.0)
            except Exception:
                pass
        return _stop_locked()
