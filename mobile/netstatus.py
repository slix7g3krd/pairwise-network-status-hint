"""网络状态与弱网提示的核心策略。

模块围绕六个产品诉求组织：

* 断网按状态提示      -> :func:`nst_offline_notice`
* 恢复按自动重试      -> :func:`nst_auto_retry`
* 图片按占位兜底      -> :func:`nst_image_placeholder`
* 提交按本地暂存      -> :func:`nst_submit_cache`
* 切换按续传恢复      -> :func:`nst_resume_on_switch`
* 提示按网络类型      -> :func:`nst_type_hint`

其余函数提供配置加载、渲染、校验、指标、审计、降级、确定性与回放能力。
所有返回值都是可 JSON 序列化的普通结构，且不依赖时间、随机数或外部状态，
同一输入永远得到同一输出，便于快照测试与问题回放。
"""

from __future__ import annotations

import hashlib
import json
import math
from typing import Any, Iterable, Mapping, Sequence

# ---------------------------------------------------------------------------
# 网络类型目录
# ---------------------------------------------------------------------------

_OFFLINE = "offline"
_UNKNOWN = "unknown"
_DEFAULT_TYPE = "wifi"

#: 每种网络类型的展示与传输策略。
NETWORK_TYPES: dict[str, dict[str, Any]] = {
    "wifi": {
        "label": "Wi-Fi",
        "quality": "good",
        "metered": False,
        "severity": "info",
        "show_warning": False,
        "suppress_spinner": False,
        "hint": "Wi-Fi 网络良好",
        "max_image_quality": "original",
        "prefetch": True,
    },
    "ethernet": {
        "label": "有线网络",
        "quality": "good",
        "metered": False,
        "severity": "info",
        "show_warning": False,
        "suppress_spinner": False,
        "hint": "有线网络良好",
        "max_image_quality": "original",
        "prefetch": True,
    },
    "cellular_5g": {
        "label": "5G",
        "quality": "good",
        "metered": True,
        "severity": "info",
        "show_warning": True,
        "suppress_spinner": False,
        "hint": "正在使用 5G 流量",
        "max_image_quality": "high",
        "prefetch": True,
    },
    "cellular_4g": {
        "label": "4G",
        "quality": "fair",
        "metered": True,
        "severity": "info",
        "show_warning": True,
        "suppress_spinner": False,
        "hint": "正在使用 4G 流量，大图会按需加载",
        "max_image_quality": "high",
        "prefetch": False,
    },
    "cellular_3g": {
        "label": "3G",
        "quality": "weak",
        "metered": True,
        "severity": "warning",
        "show_warning": True,
        "suppress_spinner": True,
        "hint": "弱网，加载可能较慢，已延迟加载图片",
        "max_image_quality": "medium",
        "prefetch": False,
    },
    "cellular_2g": {
        "label": "2G",
        "quality": "poor",
        "metered": True,
        "severity": "warning",
        "show_warning": True,
        "suppress_spinner": True,
        "hint": "网络极慢，已开启省流模式",
        "max_image_quality": "low",
        "prefetch": False,
    },
    _OFFLINE: {
        "label": "无网络",
        "quality": "none",
        "metered": False,
        "severity": "error",
        "show_warning": True,
        "suppress_spinner": True,
        "hint": "网络已断开，请检查连接",
        "max_image_quality": "placeholder",
        "prefetch": False,
    },
    _UNKNOWN: {
        "label": "网络",
        "quality": "unknown",
        "metered": False,
        "severity": "info",
        "show_warning": False,
        "suppress_spinner": False,
        "hint": "网络状态未知，正在检测",
        "max_image_quality": "medium",
        "prefetch": False,
    },
}

_TYPE_ALIASES = {
    "wi-fi": "wifi",
    "wlan": "wifi",
    "lan": "ethernet",
    "wired": "ethernet",
    "5g": "cellular_5g",
    "4g": "cellular_4g",
    "3g": "cellular_3g",
    "2g": "cellular_2g",
    "lte": "cellular_4g",
    "cellular": "cellular_4g",
    "mobile": "cellular_4g",
    "none": _OFFLINE,
    "no_network": _OFFLINE,
    "disconnected": _OFFLINE,
}

DEFAULT_CONFIG: dict[str, Any] = {
    "retry": {
        "base_delay_ms": 500,
        "max_delay_ms": 30_000,
        "max_attempts": 5,
        "strategy": "exponential_jitter",
        "honor_retry_after": True,
    },
    "image": {
        "skeleton": True,
        "min_display_ms": 300,
        "degrade_types": ["cellular_3g", "cellular_2g"],
        "low_quality_blur": True,
    },
    "submit": {
        "persist": True,
        "max_drafts": 50,
        "idempotent": True,
        "notify": "已暂存，联网后自动提交",
    },
    "download": {
        "resume": True,
        "chunk_size": 262_144,
        "require_range_support": False,
    },
}

# ---------------------------------------------------------------------------
# 通用辅助
# ---------------------------------------------------------------------------


def _canonical(value: Any) -> str:
    """稳定序列化，键排序、紧凑分隔符。"""
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _fingerprint(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _digest(value: Any) -> str:
    return _fingerprint(value)[:16]


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _merge(base: Mapping[str, Any], override: Mapping[str, Any] | None) -> dict[str, Any]:
    """深合并非空映射，不修改入参。"""
    merged = json.loads(json.dumps(base))
    if not isinstance(override, Mapping):
        return merged
    for key, item in override.items():
        if isinstance(item, Mapping) and isinstance(merged.get(key), Mapping):
            merged[key] = _merge(merged[key], item)
        else:
            merged[key] = item
    return merged


def _normalize_type(value: Any) -> str:
    if not isinstance(value, str):
        return _UNKNOWN
    key = value.strip().lower().replace("-", "_")
    key = _TYPE_ALIASES.get(key, key)
    if key in NETWORK_TYPES:
        return key
    return _UNKNOWN


def _coerce_number(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)) and math.isfinite(float(value)):
        return float(value)
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def _as_state(value: Any = None) -> dict[str, Any]:
    """把多种调用形式统一成状态字典。

    支持 ``None``、字符串类型名、布尔在线状态、数字（0 视为离线）、以及
    已有的状态映射。未知输入回落为 Wi-Fi 在线。
    """
    if isinstance(value, Mapping):
        raw = dict(value)
        state = raw.get("state")
        if isinstance(state, Mapping):
            raw = {**state, **raw}
        online = raw.get("online")
        type_value = raw.get("type", raw.get("network_type", raw.get("transport")))
    elif isinstance(value, str):
        raw = {}
        type_value = value
        online = value.strip().lower() not in {_OFFLINE, "none", "no_network", "disconnected"}
    elif isinstance(value, bool):
        raw = {}
        online = value
        type_value = None if value else _OFFLINE
    elif isinstance(value, (int, float)):
        raw = {}
        online = _coerce_number(value) != 0
        type_value = None if online else _OFFLINE
    else:
        raw = {}
        online = None
        type_value = None

    if type_value is None:
        type_value = _DEFAULT_TYPE if online is not False else _OFFLINE
    network_type = _normalize_type(type_value)
    if online is None:
        online = network_type != _OFFLINE
    online = bool(online)
    if not online:
        network_type = _OFFLINE
    elif network_type == _OFFLINE:
        # 类型与在线状态矛盾时以类型为准
        online = False

    signal = raw.get("signal", raw.get("signal_strength"))
    if signal is None:
        signal = 4
    signal_value = int(_clamp(_coerce_number(signal, 4), 0, 5))
    rtt = _coerce_number(raw.get("rtt_ms", raw.get("rtt", 0)), 0.0)
    if rtt < 0:
        rtt = 0.0

    metered = raw.get("metered")
    if metered is None:
        metered = NETWORK_TYPES[network_type]["metered"]
    metered = bool(metered) and online

    return {
        "online": online,
        "type": network_type,
        "label": NETWORK_TYPES[network_type]["label"],
        "quality": NETWORK_TYPES[network_type]["quality"],
        "severity": NETWORK_TYPES[network_type]["severity"],
        "metered": metered,
        "signal": signal_value,
        "rtt_ms": round(rtt, 1),
    }


def _as_config(value: Any = None) -> dict[str, Any]:
    if isinstance(value, Mapping):
        override = value.get("config") if isinstance(value.get("config"), Mapping) else value
        return _merge(DEFAULT_CONFIG, override)
    return _merge(DEFAULT_CONFIG, None)


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return list(value)
    if isinstance(value, tuple):
        return list(value)
    if isinstance(value, Mapping) or isinstance(value, (str, bytes)):
        return [value]
    if isinstance(value, Iterable):
        return list(value)
    return [value]


def _backoff_delay(attempt: int, config: Mapping[str, Any]) -> int:
    """指数退避 + 确定性抖动（0.85~1.0），无随机源。"""
    retry = config["retry"]
    base = _coerce_number(retry.get("base_delay_ms"), 500.0)
    cap = _coerce_number(retry.get("max_delay_ms"), 30_000.0)
    exponent = max(0, int(attempt))
    raw = base * (2 ** min(exponent, 16))
    jitter = 0.85 + 0.15 * (int(_digest({"attempt": exponent})[:4], 16) / 0xFFFF)
    return int(_clamp(raw * jitter, base, cap))


# ---------------------------------------------------------------------------
# 六个产品入口
# ---------------------------------------------------------------------------


def nst_offline_notice(state: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """断网时给出明确状态提示，而不是一直转圈。

    返回的 ``show_spinner`` 恒为 ``False``；``preserve_content`` 表明页面
    已有的数据与用户输入需要保留，避免白屏或内容丢失。
    """
    current = _as_state(state)
    notice = {
        "kind": _OFFLINE,
        "state": _OFFLINE,
        "active": not current["online"],
        "title": "网络已断开",
        "message": "当前无法连接网络，页面内容已保留。",
        "hint": NETWORK_TYPES[_OFFLINE]["hint"],
        "severity": "error",
        "show_spinner": False,
        "spinner_action": "stop",
        "preserve_content": True,
        "actions": [
            {"id": "retry", "label": "重试", "enabled": True},
            {"id": "settings", "label": "打开网络设置", "enabled": True},
        ],
        "aria_live": "assertive",
        "offline_since": "unknown",
        "source": current,
    }
    return notice


def nst_auto_retry(attempt: Any = 0, state: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """网络恢复后自动重试。

    离线时返回 ``wait_for_network``：不消耗重试次数，监听网络恢复事件后立即
    发起第一次重试。在线失败时按指数退避重试，次数耗尽后交由用户手动操作。
    """
    if isinstance(attempt, Mapping) and state is None:
        state, attempt = attempt, 0
    if state is None and kwargs.get("network_state") is not None:
        state = kwargs["network_state"]
    current = _as_state(state)
    config = _as_config(kwargs.get("config"))
    attempt_index = max(0, int(_coerce_number(attempt, 0)))
    max_attempts = max(0, int(_coerce_number(config["retry"].get("max_attempts"), 5)))

    if not current["online"]:
        return {
            "kind": "auto_retry",
            "should_retry": True,
            "reason": "wait_for_network",
            "trigger": "connectivity_change",
            "attempt": attempt_index,
            "next_attempt": attempt_index,
            "delay_ms": 0,
            "max_attempts": max_attempts,
            "exhausted": False,
            "auto": True,
            "show_manual_action": False,
            "state": current,
        }

    if attempt_index >= max_attempts:
        return {
            "kind": "auto_retry",
            "should_retry": False,
            "reason": "attempts_exhausted",
            "trigger": "manual",
            "attempt": attempt_index,
            "next_attempt": None,
            "delay_ms": 0,
            "max_attempts": max_attempts,
            "exhausted": True,
            "auto": False,
            "show_manual_action": True,
            "state": current,
        }

    return {
        "kind": "auto_retry",
        "should_retry": True,
        "reason": "transient_failure",
        "trigger": "timer",
        "attempt": attempt_index,
        "next_attempt": attempt_index + 1,
        "delay_ms": _backoff_delay(attempt_index, config),
        "max_attempts": max_attempts,
        "exhausted": False,
        "auto": True,
        "show_manual_action": False,
        "state": current,
    }


def nst_image_placeholder(spec: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """图片加载中/失败时的占位兜底，避免灰色块和无提示停顿。

    ``spec`` 可以是整数宽、``(宽, 高)``、或带 ``width/height/progress/loaded``
    的映射。占位区域保持原始宽高比，加载完成后不会造成页面跳动。
    """
    raw: dict[str, Any] = {}
    if isinstance(spec, Mapping):
        raw = dict(spec)
    elif isinstance(spec, (tuple, list)) and spec:
        raw = {"width": spec[0], "height": spec[1] if len(spec) > 1 else None}
    elif isinstance(spec, (int, float)) and not isinstance(spec, bool):
        raw = {"width": spec}

    width = int(_clamp(_coerce_number(raw.get("width", kwargs.get("width", 320)), 320), 1, 10_000))
    height_raw = raw.get("height", kwargs.get("height"))
    if height_raw is None:
        height = int(round(width * 9 / 16))
    else:
        height = int(_clamp(_coerce_number(height_raw, round(width * 9 / 16)), 1, 10_000))
    if width <= 1:
        width = 320
        height = 180
    ratio = round(width / height, 4)

    state_value = raw.get("state", kwargs.get("state", "loading"))
    state_name = str(state_value).lower()
    if state_name in {"failed", "error", "offline"}:
        state_name = "failed"
    elif state_name in {"loaded", "done", "success"}:
        state_name = "loaded"
    else:
        state_name = "loading"

    loaded = _coerce_number(raw.get("loaded", raw.get("progress", 0)), 0.0)
    if loaded > 1.0:
        loaded = loaded / 100.0
    progress = int(_clamp(loaded * 100, 0, 100)) if raw.get("loaded", raw.get("progress")) is not None else 0
    if state_name == "loaded":
        progress = 100

    placeholder = {
        "kind": "image_placeholder",
        "state": state_name,
        "width": width,
        "height": height,
        "aspect_ratio": ratio,
        "skeleton": True,
        "preserve_layout": True,
        "progress": progress,
        "dominant_color": "#%s" % _digest({"w": width, "h": height})[:6],
        "blur": True,
        "alt": "图片加载中" if state_name == "loading" else "图片加载失败，点击重试",
        "show_retry": state_name == "failed",
        "show_spinner": False,
        "fallback_icon": "image",
        "cache_key": _digest({"w": width, "h": height, "src": raw.get("src", "")}),
    }
    if state_name == "loaded":
        placeholder["show_retry"] = False
        placeholder["alt"] = raw.get("alt", "图片")
    return placeholder


def nst_submit_cache(payload: Any = None, state: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """离线提交时先本地暂存，联网后自动补发，内容不丢失。

    ``payload`` 为任意可序列化的表单内容；返回结果包含幂等键，重复补发
    不会产生重复订单。
    """
    if isinstance(payload, Mapping) and "payload" in payload and state is None:
        envelope = dict(payload)
        payload = envelope.get("payload")
        state = envelope.get("state")
    current = _as_state(state)
    config = _as_config(kwargs.get("config"))
    submit_config = config["submit"]

    draft_id = _digest({"payload": payload, "type": current["type"]})
    idempotency_key = _digest({"payload": payload})
    offline = not current["online"]
    stored = bool(submit_config.get("persist", True))

    result = {
        "kind": "submit_cache",
        "state": "queued" if offline else "sending",
        "offline": offline,
        "stored_locally": stored,
        "draft_id": draft_id,
        "idempotency_key": idempotency_key,
        "queue_position": 1 if offline else 0,
        "sync_on_reconnect": stored,
        "max_drafts": int(_coerce_number(submit_config.get("max_drafts"), 50)),
        "content_preserved": True,
        "retry_on_restore": True,
        "message": submit_config.get("notify") if offline else "正在提交，请稍候",
        "payload_fingerprint": _digest(payload),
        "state_snapshot": current,
    }
    return result


def nst_resume_on_switch(task: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """从 Wi-Fi 切到流量（或反向）时，按已下载偏移续传而不是从头开始。

    ``task`` 映射可含 ``bytes_total``、``bytes_done``、``range_supported``、
    ``etag``、``url``。服务端不支持 Range 时给出 ``restart`` 策略并保留提示。
    """
    raw: dict[str, Any] = {}
    if isinstance(task, Mapping):
        raw = dict(task)
        inner = raw.get("task")
        if isinstance(inner, Mapping):
            raw = {**inner, **raw}
    elif isinstance(task, (int, float)) and not isinstance(task, bool):
        raw = {"bytes_done": task}

    config = _as_config(kwargs.get("config"))
    total = _coerce_number(raw.get("bytes_total", raw.get("total", 0)), 0.0)
    done = _coerce_number(raw.get("bytes_done", raw.get("done", 0)), 0.0)
    done = _clamp(done, 0, total if total > 0 else done)
    remaining = max(0.0, total - done) if total > 0 else 0.0

    from_type = _normalize_type(raw.get("from_type", raw.get("source_type", "wifi")))
    to_type = _normalize_type(raw.get("to_type", raw.get("target_type", kwargs.get("to_type", "cellular_4g"))))
    if from_type == _OFFLINE and to_type != _OFFLINE:
        to_type = _normalize_type(raw.get("to_type", _DEFAULT_TYPE))

    range_supported = raw.get("range_supported")
    if range_supported is None:
        range_supported = not bool(config["download"].get("require_range_support", False))
    range_supported = bool(range_supported)

    can_resume = (
        bool(config["download"].get("resume", True))
        and done > 0
        and range_supported
        and (total <= 0 or done < total)
        and to_type != _OFFLINE
    )
    if not can_resume:
        strategy = "wait_for_network" if to_type == _OFFLINE else ("restart" if not range_supported else "fresh")
    else:
        strategy = "resume"

    start = int(done)
    end = int(total - 1) if total > 0 else None
    headers = {}
    if can_resume:
        headers["Range"] = "bytes=%d-%s" % (start, "" if end is None else end)
        etag = raw.get("etag")
        if etag:
            headers["If-Range"] = str(etag)

    return {
        "kind": "download_resume",
        "strategy": strategy,
        "can_resume": can_resume,
        "resume_offset": start if can_resume else 0,
        "bytes_done": int(done),
        "bytes_total": int(total) if total > 0 else None,
        "remaining_bytes": int(remaining) if total > 0 else None,
        "progress": int(round(done / total * 100)) if total > 0 else 0,
        "from_type": from_type,
        "to_type": to_type,
        "headers": headers,
        "chunk_size": int(_coerce_number(config["download"].get("chunk_size"), 262_144)),
        "keep_partial_file": done > 0,
        "message": {
            "resume": "网络已切换，已从上次进度继续下载",
            "restart": "当前网络不支持断点续传，将重新下载",
            "wait_for_network": "网络已断开，下载已暂停，恢复后继续",
            "fresh": "开始下载",
        }[strategy],
        "state_snapshot": _as_state(to_type),
    }


def nst_type_hint(state: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """按当前网络类型给出差异化提示与加载策略。

    Wi-Fi 不打扰；5G/4G 仅提示正在消耗流量；3G/2G 降级图片与预取；
    离线时转为错误态并隐藏转圈。
    """
    current = _as_state(state)
    meta = NETWORK_TYPES[current["type"]]
    config = _as_config(kwargs.get("config"))
    image_config = config["image"]
    degraded = current["type"] in image_config.get("degrade_types", [])

    return {
        "kind": "network_type_hint",
        "type": current["type"],
        "label": meta["label"],
        "message": meta["hint"],
        "severity": meta["severity"],
        "quality": meta["quality"],
        "metered": current["metered"],
        "show_warning": bool(meta["show_warning"]),
        "show_spinner": not bool(meta["suppress_spinner"]),
        "degrade_images": degraded,
        "image_quality": meta["max_image_quality"],
        "prefetch": bool(meta["prefetch"] and current["online"]),
        "suggest_save_data": current["metered"] and current["quality"] in {"weak", "poor"},
        "signal": current["signal"],
        "rtt_ms": current["rtt_ms"],
        "state": current,
    }


# ---------------------------------------------------------------------------
# 基础设施入口
# ---------------------------------------------------------------------------


def load_netstatus(source: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """从事件、状态或配置载入网络状态快照。"""
    if isinstance(source, Mapping):
        if "payload" in source and isinstance(source["payload"], Mapping):
            source = source["payload"]
        state = _as_state(source.get("state", source.get("network", source)))
        config = _as_config(source.get("config", kwargs.get("config")))
    else:
        state = _as_state(source)
        config = _as_config(kwargs.get("config"))
    return {
        "kind": "network_state",
        "state": state,
        "config": config,
        "online": state["online"],
        "type": state["type"],
        "loaded": True,
        "fingerprint": _fingerprint({"state": state, "config": config}),
    }


def build_netstatus(spec: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """构建完整状态与策略快照，供渲染层消费。"""
    source = spec if isinstance(spec, Mapping) else {}
    state = _as_state(source.get("state", source.get("network", spec)))
    config = _as_config(source.get("config", kwargs.get("config")))
    hint = nst_type_hint(state, config=config)
    notice = nst_offline_notice(state) if not state["online"] else None
    retry = nst_auto_retry(0, state, config=config)
    return {
        "kind": "network_snapshot",
        "state": state,
        "config": config,
        "hint": hint,
        "offline_notice": notice,
        "retry": retry,
        "capabilities": {
            "can_load_content": state["online"],
            "can_auto_retry": True,
            "can_cache_submit": bool(config["submit"].get("persist", True)),
            "can_resume_download": bool(config["download"].get("resume", True)),
            "can_prefetch": hint["prefetch"],
        },
        "fingerprint": _fingerprint({"state": state, "config": config}),
    }


def render_netstatus(snapshot: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """把状态快照渲染成可直接绑定到 UI 的结构。"""
    if isinstance(snapshot, Mapping) and snapshot.get("kind") == "network_snapshot":
        data = dict(snapshot)
    else:
        data = build_netstatus(snapshot, **kwargs)

    state = _as_state(data.get("state"))
    hint = data.get("hint") or nst_type_hint(state)
    notice = data.get("offline_notice")
    if not state["online"] and notice is None:
        notice = nst_offline_notice(state)

    banner = None
    if notice is not None:
        banner = {
            "id": "offline",
            "text": notice["title"],
            "detail": notice["message"],
            "severity": notice["severity"],
            "icon": "wifi_off",
            "actions": notice["actions"],
            "dismissible": False,
        }
    elif hint["show_warning"]:
        banner = {
            "id": "network_%s" % state["type"],
            "text": hint["label"],
            "detail": hint["message"],
            "severity": hint["severity"],
            "icon": "signal_cellular_alt" if state["metered"] else "wifi",
            "actions": [{"id": "dismiss", "label": "知道了", "enabled": True}],
            "dismissible": true_value(state, True),
        }

    badges = [
        {
            "id": "network",
            "label": hint["label"],
            "color": {"good": "green", "fair": "blue", "weak": "orange", "poor": "red"}.get(hint["quality"], "gray"),
        }
    ]
    if state["metered"]:
        badges.append({"id": "metered", "label": "流量", "color": "orange"})

    return {
        "kind": "rendered_network_status",
        "banner": banner,
        "badges": badges,
        "spinner": {
            "visible": state["online"] and hint["show_spinner"],
            "hidden_reason": (
                None if state["online"] and hint["show_spinner"]
                else "offline" if not state["online"]
                else "weak_network"
            ),
        },
        "content_state": "ok" if state["online"] else "cached",
        "aria_live": "assertive" if not state["online"] else "polite",
        "announcement": (notice["message"] if notice else hint["message"]),
        "state": state,
        "fingerprint": _fingerprint({"banner": banner, "badges": badges}),
    }


def validate_netstatus(value: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """校验状态或配置，返回错误与警告列表。"""
    config = _as_config(value)
    state = _as_state(value if not isinstance(value, Mapping) or "state" not in value else value.get("state"))
    errors: list[str] = []
    warnings: list[str] = []

    if state["type"] not in NETWORK_TYPES:
        errors.append("unknown network type: %s" % state["type"])
    if not 0 <= state["signal"] <= 5:
        errors.append("signal out of range: %s" % state["signal"])
    if state["rtt_ms"] < 0:
        errors.append("rtt_ms must be >= 0")
    if not state["online"]:
        if state["type"] != _OFFLINE:
            errors.append("offline state must use offline type")
        if state["metered"]:
            warnings.append("offline state should not be metered")

    retry = config["retry"]
    if _coerce_number(retry.get("max_attempts"), 0) <= 0 and retry.get("auto", True):
        warnings.append("max_attempts is 0, retries disabled")
    if _coerce_number(retry.get("base_delay_ms"), 0) > _coerce_number(retry.get("max_delay_ms"), 0):
        errors.append("base_delay_ms exceeds max_delay_ms")
    if _coerce_number(config["submit"].get("max_drafts"), 1) <= 0:
        errors.append("submit.max_drafts must be positive")
    if _coerce_number(config["download"].get("chunk_size"), 1) <= 0:
        errors.append("download.chunk_size must be positive")

    return {
        "kind": "validation",
        "valid": not errors,
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "checked": ["state", "retry", "image", "submit", "download"],
        "state": state,
    }


def metrics_netstatus(events: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """统计网络体验指标：离线时长、重试、缓存提交、续传字节。"""
    items = _as_list(events)
    counters = {
        "events": len(items),
        "offline_count": 0,
        "restore_count": 0,
        "retry_count": 0,
        "retry_exhausted": 0,
        "submit_cached": 0,
        "submit_synced": 0,
        "download_resumed": 0,
        "download_restarted": 0,
        "placeholder_shown": 0,
        "spinner_leaks": 0,
        "cached_bytes": 0,
    }
    for item in items:
        if not isinstance(item, Mapping):
            continue
        kind = str(item.get("kind", item.get("event", ""))).lower()
        status = str(item.get("state", item.get("status", ""))).lower()
        if kind in {"offline", "disconnect"} or status == _OFFLINE:
            counters["offline_count"] += 1
        if kind in {"online", "restore", "reconnect"}:
            counters["restore_count"] += 1
        if "retry" in kind:
            counters["retry_count"] += 1
            if item.get("exhausted"):
                counters["retry_exhausted"] += 1
        if kind in {"submit_cache", "submit"} and status in {"queued", "cached"}:
            counters["submit_cached"] += 1
        if kind in {"submit_cache", "submit"} and status in {"synced", "sent"}:
            counters["submit_synced"] += 1
        if kind == "download_resume":
            if item.get("can_resume"):
                counters["download_resumed"] += 1
                counters["cached_bytes"] += int(_coerce_number(item.get("resume_offset"), 0))
            elif item.get("strategy") == "restart":
                counters["download_restarted"] += 1
        if kind == "image_placeholder":
            counters["placeholder_shown"] += 1
        if item.get("show_spinner") is True and status == _OFFLINE:
            counters["spinner_leaks"] += 1

    restores = counters["restore_count"]
    offline = counters["offline_count"]
    total_transitions = restores + offline
    return {
        "kind": "network_metrics",
        **counters,
        "restore_rate": round(restores / total_transitions, 4) if total_transitions else 0.0,
        "resume_saved_bytes": counters["cached_bytes"],
        "generated_from": len(items),
    }


def audit_netstatus(events: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """审计事件流，找出转圈、丢内容、灰块、重下等体验问题。"""
    items = _as_list(events)
    findings: list[dict[str, Any]] = []
    for index, item in enumerate(items):
        if not isinstance(item, Mapping):
            continue
        kind = str(item.get("kind", item.get("event", ""))).lower()
        state_value = str(item.get("state", item.get("status", ""))).lower()

        if state_value == _OFFLINE and item.get("show_spinner"):
            findings.append({
                "code": "OFFLINE_SPINNER",
                "severity": "high",
                "index": index,
                "message": "离线时仍在转圈，应展示断网提示",
            })
        if kind == "submit" and state_value in {"error", "failed"} and not item.get("stored_locally"):
            findings.append({
                "code": "SUBMIT_LOST",
                "severity": "high",
                "index": index,
                "message": "离线提交失败且未本地暂存，内容会丢失",
            })
        if kind == "image_placeholder" and not item.get("skeleton") and not item.get("alt"):
            findings.append({
                "code": "IMAGE_GRAY_BLOCK",
                "severity": "medium",
                "index": index,
                "message": "图片失败时缺少占位与提示",
            })
        restarted = (
            item.get("can_resume") is False and _coerce_number(item.get("bytes_done"), 0) > 0
        ) or (item.get("strategy") == "restart" and _coerce_number(item.get("bytes_done"), 0) > 0)
        if kind == "download_resume" and restarted:
            findings.append({
                "code": "DOWNLOAD_RESTARTED",
                "severity": "medium",
                "index": index,
                "message": "已下载进度未续传，任务从头开始",
            })
        retry = item.get("retry")
        if isinstance(retry, Mapping) and retry.get("should_retry") is False and not retry.get("show_manual_action"):
            findings.append({
                "code": "SILENT_RETRY_STOP",
                "severity": "medium",
                "index": index,
                "message": "重试停止但未给出手动操作入口",
            })

    return {
        "kind": "network_audit",
        "findings": findings,
        "issues": len(findings),
        "passed": not findings,
        "checked_events": len(items),
        "severity_counts": {
            level: sum(1 for f in findings if f["severity"] == level)
            for level in ("high", "medium", "low")
        },
    }


def fallback_netstatus(state: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """按网络能力给出降级链，确保断网/弱网仍有可用兜底。"""
    current = _as_state(state)
    hint = nst_type_hint(current)
    chain: list[str] = []
    if not current["online"]:
        chain = ["cached_content", "offline_notice", "local_submit_queue"]
    else:
        if hint["degrade_images"]:
            chain.extend(["low_res_image", "text_placeholder"])
        if current["metered"]:
            chain.extend(["defer_prefetch", "limit_media"])
        chain.append("online")
    return {
        "kind": "network_fallback",
        "level": "cached" if not current["online"] else ("degraded" if len(chain) > 1 else "full"),
        "chain": chain,
        "primary": chain[0],
        "use_cache": True,
        "allow_submit": True,
        "queue_submit": not current["online"],
        "image_mode": NETWORK_TYPES[current["type"]]["max_image_quality"],
        "state": current,
        "message": hint["message"],
    }


def determinism_netstatus(value: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """同一输入产生同一规范序列化与指纹，便于快照与回放对齐。"""
    payload = {
        "state": _as_state(value),
        "config": _as_config(kwargs.get("config")),
        "options": {k: v for k, v in kwargs.items() if k != "config"},
    }
    canonical = _canonical(payload)
    return {
        "kind": "determinism",
        "canonical": canonical,
        "fingerprint": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        "stable": True,
        "length": len(canonical),
        "revision": _digest(payload),
    }


def replay_netstatus(events: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """回放事件流，输出逐帧状态与关键动作（提示、重试、暂存、续传）。"""
    items = _as_list(events)
    timeline: list[dict[str, Any]] = []
    enriched: list[dict[str, Any]] = []
    state: dict[str, Any] = _as_state(kwargs.get("state"))
    retry_attempts = 0

    for index, item in enumerate(items):
        if not isinstance(item, Mapping):
            continue
        kind = str(item.get("kind", item.get("event", ""))).lower()
        transition = None
        action = None

        if kind in {"offline", "disconnect"} or str(item.get("state", "")).lower() == _OFFLINE:
            state = _as_state(_OFFLINE)
            transition = "online->offline"
            action = nst_offline_notice(state)
        elif kind in {"online", "restore", "reconnect"}:
            new_type = _normalize_type(item.get("type", _DEFAULT_TYPE))
            state = _as_state(new_type if new_type != _OFFLINE else _DEFAULT_TYPE)
            transition = "offline->online"
            action = nst_auto_retry(retry_attempts, state)
            action["trigger"] = "connectivity_change"
        elif kind == "retry":
            retry_attempts = int(_coerce_number(item.get("attempt"), retry_attempts + 1))
            action = nst_auto_retry(retry_attempts, state)
        elif kind == "submit":
            action = nst_submit_cache(item.get("payload"), state)
        elif kind == "download":
            action = nst_resume_on_switch({
                "bytes_total": item.get("bytes_total", 0),
                "bytes_done": item.get("bytes_done", 0),
                "from_type": item.get("from_type", state["type"]),
                "to_type": item.get("to_type", state["type"]),
                "etag": item.get("etag"),
            })
        elif kind == "image":
            action = nst_image_placeholder({
                "width": item.get("width", 320),
                "height": item.get("height"),
                "state": item.get("state", "loading"),
                "progress": item.get("progress"),
            })

        timeline.append({
            "index": index,
            "event": kind or "unknown",
            "transition": transition,
            "state": state,
            "action": action,
            "fingerprint": _fingerprint({"i": index, "state": state, "action": action}),
        })
        if action is not None:
            merged = {
                key: value
                for key, value in action.items()
                if key not in {"kind", "state_snapshot"}
            }
            merged.update(dict(item))
            merged["kind"] = kind if transition else action.get("kind", kind)
            merged["event"] = kind
            enriched.append(merged)

    return {
        "kind": "replay",
        "frames": timeline,
        "steps": len(timeline),
        "final_state": state,
        "final_fingerprint": _fingerprint(state),
        "transitions": sum(1 for frame in timeline if frame["transition"]),
        "metrics": metrics_netstatus(enriched),
    }


def true_value(value: Any, default: bool = False) -> bool:
    """宽松布尔解析，供渲染层使用。"""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return default
