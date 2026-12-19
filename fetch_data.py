#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
拉取企业微信「日程」+「待办」，归一化为桌面小组件可读的 data.json。

设计要点：
1. 单个模块拉取失败（如机器人权限过期 errcode 850003）时，只记录错误并沿用
   上一次 data.json 里该模块的旧数据，绝不用空数组覆盖，避免小组件"变空"。
2. 输出文件先写 .tmp 再原子替换，防止小组件读到写了一半的 JSON。
3. 日程不落 schedule_id（重复日程靠「id + 开始时间」在拉取阶段去重）。
   待办必须留下 todo_id，否则小组件无法回写完成 / 改期 / 删除。
"""

import fcntl
import glob
import platform
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta

BASE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE, "data")
OUT_PATH = os.path.join(DATA_DIR, "data.json")
TIME_FMT = "%Y-%m-%d %H:%M:%S"

# 已完成待办只取最近的一批：历史完成项会无限累积，
# 全量拉回来每页都要一次 CLI 调用，刷新会越来越慢
DONE_MAX_PAGES = 5     # 最多翻 5 页（20 条/页）
DONE_KEEP = 60         # 按完成时间倒序后只留最近 60 条

# 待办来源枚举 -> 可读名称
SOURCE_MAP = {
    "single_chat": "单聊",
    "group_chat": "群聊",
    "doc": "文档",
    "ai_summary": "智能总结",
    "meeting_summary": "会议纪要",
    "face_chat": "面聊",
    "fused_doc": "融合文档",
    "smart_sheet": "智能表格",
    "smart_doc": "智能文档",
    "JSAPI": "接口创建",
}

REPEAT_MAP = {
    "daily": "每天",
    "weekly": "每周",
    "monthly": "每月",
    "monthly_on_the_nth_day": "每月",
    "yearly": "每年",
    "yearly_on_the_nth_day": "每年",
    "work_day": "工作日",
}

# 小组件自己建的待办。企微对接口创建的条目不回 source，刷新一次就会把
# 本地写的「桌面小组件」冲掉；只靠创建者名字以「机器人」结尾也不稳。
# 所以把这些 todo_id 记在 data.json 里，刷新后仍标回这个来源，界面才改得动。
WIDGET_SOURCE = "桌面小组件"


class SnapshotError(Exception):
    """data.json 在，但读不出来。此时绝不能用一份新内容把它换掉。"""


def extract_auth_url(help_message):
    """从 help_message 的 markdown 链接里取出最新授权地址"""
    import re
    m = re.search(r"\((https?://[^)\s]+)\)", help_message or "")
    return m.group(1) if m else ""


# ---------------------------------------------------------------- CLI 定位
# 坑：从 Finder / Dock 启动的小组件，PATH 只有 /usr/bin:/bin:/usr/sbin:/sbin，
# 而 wecom-cli 装在 ~/.workbuddy/... 这类目录里，`subprocess(["wecom-cli"])` 直接
# FileNotFoundError → 两个模块全失败 → 数据被写成空（实测「点刷新就没数据」）。
# 所以这里不能只信 PATH：显式扫一遍常见安装位置，并把它们补进子进程 PATH
# （wecom-cli 的 shebang 是 `#!/usr/bin/env node`，找不到 node 同样会挂）。

_CLI_EXTRA_DIRS = [
    os.path.expanduser("~/.workbuddy/binaries/node/cli-connector-packages/bin"),
    os.path.expanduser("~/.workbuddy/binaries/node/versions"),
    os.path.expanduser("~/.workbuddy/binaries/node/versions/.locks/bin"),
    os.path.expanduser("~/.workbuddy/binaries/python/versions"),
    os.path.expanduser("~/.octop/bin"),
    os.path.expanduser("~/bin"),
    os.path.expanduser("~/.local/bin"),
    "/usr/local/bin",
    "/opt/homebrew/bin",
]

_cli_cache = {"path": None, "env": None, "proxy_off": None}

# ⚠️ 环境代理会把企业微信 API 拖死（2026-11-25 排查了两小时）：
# 本机 GUI 会话被 `launchctl setenv` 注入了 http(s)_proxy=127.0.0.1:9098（给 xray/云梯
# 这类不读系统代理的 Rust/Electron 应用用的）。云梯一没开，9098 上没人监听，而 CLI
# 的请求层认这几个变量 → 每个调用 0.1 秒内失败：
#   893101 Request failed: error sending request for url (https://qyapi.weixin.qq.com/...)
# 表现出来就是「待办改名 / 改时间 / 删除全失败」+「日程一直沿用上次数据」。
# 企业微信 API 全在境内、直连就行，所以子进程一律不带代理变量。
# 真要经代理出网（极少见），设 WECOM_CLI_KEEP_PROXY=1 保留原样。
_PROXY_KEYS = ("http_proxy", "https_proxy", "all_proxy")


def _cli_env():
    """给 wecom-cli 的干净环境：补全 PATH，并默认摘掉环境代理。"""
    env = os.environ.copy()
    if os.environ.get("WECOM_CLI_KEEP_PROXY", "") != "1":
        dropped = {}
        for k in list(env):
            if k.lower() in _PROXY_KEYS:
                dropped[k] = env.pop(k)
        if dropped:
            # 保险绳：个别请求层优先看 NO_PROXY，给它一个「全都不走代理」
            env["NO_PROXY"] = env["no_proxy"] = "*"
            _cli_cache["proxy_off"] = dropped.get("https_proxy") or dropped.get("HTTPS_PROXY") or "环境代理"
    extra = [d for d in _cli_dirs()]
    if extra:
        env["PATH"] = os.pathsep.join(extra) + os.pathsep + env.get("PATH", "")
    return env


def _version_bins(root):
    """~/.workbuddy/binaries/node/versions/<版本>/bin 这种带版本号的目录"""
    out = []
    try:
        for name in sorted(os.listdir(root), reverse=True):
            d = os.path.join(root, name, "bin")
            if os.path.isdir(d):
                out.append(d)
    except OSError:
        pass
    return out


def _cli_dirs():
    for d in _CLI_EXTRA_DIRS:
        if os.path.isdir(d):
            yield d
        sub = d if os.path.basename(d) == "versions" else os.path.join(d, "versions")
        if os.path.isdir(sub):
            for vd in _version_bins(sub):
                yield vd


def resolve_cli():
    """返回 wecom-cli 的绝对路径；找不到返回 None。结果缓存。"""
    if _cli_cache["path"] is not None:
        return _cli_cache["path"]

    env = _cli_env()

    explicit = os.environ.get("WECOM_CLI", "")
    if explicit and os.path.isfile(explicit) and os.access(explicit, os.X_OK):
        found = explicit
    else:
        found = shutil.which("wecom-cli")
        if not found:
            # 用补全后的 PATH 再找一次（GUI 环境的 PATH 是残缺的）
            found = shutil.which("wecom-cli", path=env["PATH"])
        if not found and sys.platform == "darwin":
            arch = {"arm64": "arm64", "x86_64": "x64"}.get(platform.machine())
            if arch:
                root = os.path.expanduser("~/.workbuddy/plugins")
                suffix = "bin/darwin-" + arch
                dirs = glob.glob(os.path.join(root, "cache/workbuddy-wecom-unified/wecom-unified/*", suffix))
                dirs.sort(key=os.path.getmtime, reverse=True)
                dirs.append(os.path.join(root, "marketplaces/workbuddy-wecom-unified/plugin", suffix))
                found = shutil.which("wecom-cli", path=os.pathsep.join(dirs))

    if found:
        _cli_cache["path"], _cli_cache["env"] = found, env
    return found


class WecomError(Exception):
    def __init__(self, errcode, errmsg, help_message=""):
        super().__init__("[%s] %s" % (errcode, errmsg))
        self.errcode = errcode
        self.errmsg = errmsg
        self.help_message = help_message
        self.auth_url = extract_auth_url(help_message)


def run_cli(args, timeout=90):
    """执行 wecom-cli，返回解析后的 results 字典。"""
    cli = resolve_cli()
    if not cli:
        raise WecomError("cli_missing",
                         "未找到 wecom-cli（已搜索 PATH 与 ~/.workbuddy、~/.octop、"
                         "/usr/local/bin 等常见位置），请先执行 npm install -g @wecom/cli")
    cmd = [cli] + args
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout,
            env=_cli_cache["env"] or None,
        )
    except FileNotFoundError:
        raise WecomError("cli_missing", "未找到 wecom-cli，请先执行 npm install -g @wecom/cli")
    except subprocess.TimeoutExpired:
        raise WecomError("timeout", "wecom-cli 执行超时")

    raw = (proc.stdout or "").strip()
    if not raw:
        raise WecomError("empty", (proc.stderr or "wecom-cli 无输出").strip()[:300])

    # 输出可能含前置非 JSON 行，从第一个 '{' 开始截取
    start = raw.find("{")
    if start < 0:
        raise WecomError("parse", raw[:300])
    try:
        obj = json.loads(raw[start:])
    except json.JSONDecodeError as e:
        raise WecomError("parse", "JSON 解析失败: %s / %s" % (e, raw[:200]))

    errcode = obj.get("errcode", 0)
    if errcode not in (0, None):
        errmsg = obj.get("errmsg", "")
        # 网络类失败且本轮摘过代理：把这件事写进错误文案，省得下次又怀疑是代理
        if _cli_cache["proxy_off"] and "error sending request" in errmsg:
            errmsg = "%s（本次已绕过环境代理 %s，仍是网络问题）" % (errmsg, _cli_cache["proxy_off"])
        raise WecomError(errcode, errmsg, obj.get("help_message", ""))

    results = obj.get("results_json")
    if isinstance(results, str):
        try:
            results = json.loads(results)
        except json.JSONDecodeError:
            raise WecomError("parse", "企业微信返回的 results_json 无法解析")
    if not isinstance(results, dict):
        # 少数接口把数据平铺在顶层
        results = {k: v for k, v in obj.items() if k not in ("errcode", "errmsg", "help_instruction", "help_message")}
    for envelope in (obj, results):
        err = envelope.get("error")
        if isinstance(err, dict):
            raise WecomError(err.get("code") or "cli_error", err.get("message") or "接口返回错误",
                             envelope.get("help_message") or obj.get("help_message", ""))
        if envelope.get("errcode"):
            raise WecomError(envelope["errcode"], envelope.get("errmsg", "接口返回错误"),
                             envelope.get("help_message") or obj.get("help_message", ""))
    if proc.returncode:
        raise WecomError("cli_exit", "wecom-cli 异常退出 (%s)" % proc.returncode)
    return results


def checked_list(result, key):
    # CLI 的合法空页可能只有 *_count=0。缺字段或错误响应不能算一次空页。
    count = result.get(key + "_count")
    rows = result.get(key, [] if count == 0 else None)
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise WecomError("parse", "企业微信未返回有效的 " + key)
    if count is not None and count != len(rows):
        raise WecomError("parse", key + " 数量不匹配")
    return rows


def clean_names(items, key="name"):
    out = []
    for it in items or []:
        if isinstance(it, dict):
            n = (it.get(key) or it.get("user_name") or "").strip()
        else:
            n = str(it).strip()
        if n:
            out.append(n)
    return out


def _is_all_day(begin_time, end_time):
    """接口不返回 is_all_day，用 00:00:00 ~ 23:59:59 推导全天日程"""
    return begin_time.endswith("00:00:00") and end_time.endswith("23:59:59")


def _fetch_span(begin_dt, end_dt, sink, budget):
    """拉取一个时间片；命中 100 条上限时二分递归，直到取全"""
    if budget[0] <= 0:
        return
    budget[0] -= 1
    results = run_cli([
        "calendar", "schedules", "list", "--json",
        json.dumps({
            "begin_time": begin_dt.strftime(TIME_FMT),
            "end_time": end_dt.strftime(TIME_FMT),
        }, ensure_ascii=False),
    ])
    lst = checked_list(results, "schedule_list")
    span = (end_dt - begin_dt).total_seconds()
    # 服务端单次最多返回 100 条，满额且跨度够大就继续二分
    if len(lst) >= 100 and span > 86400 and budget[0] > 1:
        # 边界重叠 1 秒以内，靠 schedule_key 去重。
        # 以前从 mid+1s 接着拉，秒级日程会正好落在缝里被丢掉。
        mid = begin_dt + (end_dt - begin_dt) / 2
        _fetch_span(begin_dt, mid, sink, budget)
        _fetch_span(mid, end_dt, sink, budget)
        return
    for x in lst:
        key = schedule_key(x)
        sink[key] = x


def fetch_schedules(begin_dt, end_dt):
    """按 7 天切片 + 满额二分，规避单次 100 条上限与服务端窗口限制"""
    raw = {}
    budget = [60]  # 单次刷新最多 60 次请求
    cur = begin_dt
    while cur < end_dt and budget[0] > 0:
        seg_end = min(cur + timedelta(days=7) - timedelta(seconds=1), end_dt)
        _fetch_span(cur, seg_end, raw, budget)
        cur = seg_end + timedelta(seconds=1)

    out = []
    for s in raw.values():
        begin_time = s.get("begin_time") or ""
        end_time = s.get("end_time") or ""
        meeting = s.get("meeting") or {}
        room = s.get("meeting_room") or {}
        repeat = s.get("repeat_rule") or {}
        calendar_name = (s.get("calendar_name") or "").strip()
        is_share = bool(s.get("is_share_cal"))

        repeat_label = ""
        if repeat.get("is_repeat"):
            base = REPEAT_MAP.get(repeat.get("repeat_type", ""), "周期")
            until = (repeat.get("repeat_until") or "").strip()
            if until:
                repeat_label = "%s · 截止 %s" % (base, until[:10])
            elif int(repeat.get("repeat_time") or 0) > 0:
                repeat_label = "%s · 共 %s 次" % (base, repeat.get("repeat_time"))
            else:
                repeat_label = base

        out.append({
            "subject": (s.get("subject") or "（无主题）").strip(),
            "begin": begin_time,
            "end": end_time,
            "all_day": _is_all_day(begin_time, end_time),
            "attendees": clean_names(s.get("attendees"), "name"),
            "location": (s.get("location") or "").strip(),
            "room": (room.get("meeting_room_name") or "").strip(),
            "is_meeting": bool((meeting.get("meeting_code") or "").strip()
                               or (meeting.get("meeting_link") or "").strip()),
            "creator": (s.get("creator_name") or "").strip(),
            "description": (s.get("description") or "").strip(),
            "repeat_label": repeat_label,
            "date": begin_time[:10],
            "calendar": calendar_name,
            "own": not is_share,
        })

    out.sort(key=lambda x: (x["begin"], x["subject"]))
    return out


def _todo_pages(status, max_pages):
    """按完成状态翻页拉待办原始条目（cursor 翻页，max_pages 防死循环）。"""
    items, cursor, page = [], None, 0
    while page < max_pages:
        body = {"status_filter": [status], "limit": 20}
        if cursor:
            body["cursor"] = cursor
        results = run_cli(["todo", "list", "--json", json.dumps(body, ensure_ascii=False)])
        batch = checked_list(results, "items")
        items.extend(batch)
        page += 1
        cursor = results.get("next_cursor")
        if not results.get("has_more"):
            break
        if not cursor or cursor == body.get("cursor"):
            raise WecomError("parse", "待办分页游标缺失或重复")
    return items


def _norm_todo(t):
    deadline = t.get("deadline") or {}
    dl_value = (deadline.get("value") or "").strip()
    creator = ((t.get("creator") or {}).get("user_name") or "").strip()
    return {
        # todo_id 供小组件回写（标记完成 / 改截止时间 / 重新打开）用；data.json 只存本机
        "todo_id": (t.get("todo_id") or "").strip(),
        "title": (t.get("title") or "（无标题）").strip(),
        "status": t.get("status") or "proceed",
        "user_status": t.get("user_status") or "",
        "deadline": dl_value,
        "deadline_type": deadline.get("type") or "",
        "date": dl_value[:10],
        "creator": creator,
        "followers": clean_names(t.get("followers"), "user_name"),
        "source": SOURCE_MAP.get(t.get("source") or "", ""),
        "description": (t.get("description") or "").strip(),
        "create_time": t.get("create_time") or "",
        "update_time": t.get("update_time") or "",
    }


def fetch_todos():
    """进行中 + 已完成。

    已完成单独限量并按完成时间倒序：用户历史完成过的待办会一直累积，
    全量拉回来既拖慢刷新（每页一次 CLI 调用），也会把「已完成」列表撑到没法看。
    """
    proceed = [_norm_todo(t) for t in _todo_pages("proceed", 50)]
    done = [_norm_todo(t) for t in _todo_pages("finished", DONE_MAX_PAGES)]

    done.sort(key=lambda x: x["update_time"], reverse=True)
    done = done[:DONE_KEEP]

    # 有截止时间的在前：带时刻的按时间升序，只标日期的排在同一天的时刻之后。
    # 无截止的按更新时间倒序垫底。
    # （旧排序的第三键是 update_time 的字符长度，时间戳等长，等于没排。）
    return sort_open_todos(proceed) + done


def schedule_key(item):
    """同一次拉取里给日程去重。

    重复日程的每一场经常共用一个 schedule_id、开始时间不同。只按 schedule_id
    去重会把整串重复日程收成最后一场。id 和开始时间一起当键，重叠窗口里的
    同一场仍然并成一条。
    """
    sid = str((item or {}).get("schedule_id") or "")
    begin = str((item or {}).get("begin_time") or "")
    if sid and begin:
        return sid + "|" + begin
    if sid:
        return sid
    return str((item or {}).get("subject") or "") + "|" + begin


def sort_open_todos(items):
    """进行中待办：有截止的在前，同一天里「只标日期」排在具体时刻之后；无截止的按更新时间倒序。"""
    with_dl = [x for x in items if (x.get("deadline") or "")]
    no_dl = [x for x in items if not (x.get("deadline") or "")]

    def dl_key(x):
        dl = x.get("deadline") or ""
        if x.get("deadline_type") == "datetime" or len(dl) > 10:
            return dl
        return dl[:10] + " 99:99:99"

    with_dl.sort(key=dl_key)
    no_dl.sort(key=lambda x: x.get("update_time") or "", reverse=True)
    return with_dl + no_dl


def read_snapshot():
    """读 data.json。返回 (payload, existed, ok)。

    ok=False 表示文件在但解析不了 —— 调用方必须停止覆盖。
    """
    if not os.path.exists(OUT_PATH):
        return {}, False, True
    try:
        with open(OUT_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None, True, False
    if not isinstance(data, dict):
        return None, True, False
    return data, True, True


def load_previous():
    payload, _existed, ok = read_snapshot()
    if not ok or not payload:
        return {}
    return payload


class DataLock(object):
    """data.json 的读写锁。刷新、新建、改待办会同时写这一份文件。"""

    def __enter__(self):
        os.makedirs(DATA_DIR, exist_ok=True)
        self.fd = os.open(OUT_PATH + ".lock", os.O_CREAT | os.O_RDWR, 0o644)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
        finally:
            os.close(self.fd)


def atomic_write(payload):
    """先写独立临时文件再替换。临时名带 pid 和时间，避免两个写入共用一个 .tmp。"""
    os.makedirs(DATA_DIR, exist_ok=True)
    uniq = time.time_ns() if hasattr(time, "time_ns") else int(time.time() * 1000000)
    tmp = "%s.tmp.%d.%d" % (OUT_PATH, os.getpid(), uniq)
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, OUT_PATH)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def locked_update(mutator):
    """在独占锁里读-改-写。mutator(payload) 返回新字典；返回 None 表示不写。

    文件损坏时抛 SnapshotError，不覆盖。
    """
    with DataLock():
        payload, existed, ok = read_snapshot()
        if existed and not ok:
            raise SnapshotError("本地 data.json 无法读取，已停止写入以免把日程和待办覆盖掉")
        base = payload if isinstance(payload, dict) else {}
        updated = mutator(base)
        if updated is None:
            return None
        atomic_write(updated)
        return updated


def _dicts(items):
    return [t for t in (items or []) if isinstance(t, dict)]


def widget_id_set(payload):
    """小组件创建过的 todo_id：显式名单 + 来源标记 + 创建者以「机器人」结尾。"""
    ids = set()
    if isinstance(payload, dict):
        raw = payload.get("widget_todo_ids") or []
        if isinstance(raw, list):
            ids.update(str(x) for x in raw if x)
        todos = payload.get("todos") or []
    else:
        todos = payload or []
    for t in _dicts(todos):
        tid = t.get("todo_id") or ""
        if not tid:
            continue
        if (t.get("source") or "") == WIDGET_SOURCE or str(t.get("creator") or "").endswith("机器人"):
            ids.add(tid)
    return ids


def stamp_widget_source(todos, ids):
    """接口没给 source 时，把小组件自己建的标回来，刷新后才改得动。"""
    for t in todos:
        tid = t.get("todo_id") or ""
        if tid and tid in ids and not (t.get("source") or "").strip():
            t["source"] = WIDGET_SOURCE
    return todos


def prune_widget_ids(ids, todos):
    live = {t.get("todo_id") for t in todos if t.get("todo_id")}
    return sorted(i for i in ids if i in live)


def remember_widget_id(payload, todo_id):
    todos = _dicts(payload.get("todos"))
    ids = widget_id_set(payload)
    if todo_id:
        ids.add(todo_id)
    payload["widget_todo_ids"] = prune_widget_ids(ids, todos)
    stamp_widget_source(todos, ids)
    payload["todos"] = todos
    return payload


def empty_decision(items, prev_items, prev_is_demo, streak):
    """空列表要不要信。

    返回 (items_out, used_prev, new_streak)。
    一次刷新里的那次重试由调用方做完，这里只看「这一轮的最终结果」。

    第一次「有数据变成没数据」仍沿用旧数据（接口偶发空列表，实测过一次把 221 条刷没）。
    下一次刷新还是空，才接受为空 —— 否则日程滚出窗口、或在企微里删光待办之后，
    旧数据会永远留在界面上。
    """
    items = list(items or [])
    prev_items = list(prev_items or [])
    try:
        streak = int(streak or 0)
    except (TypeError, ValueError):
        streak = 0
    if items or prev_is_demo or not prev_items:
        return items, False, 0
    if streak >= 1:
        return [], False, 0
    return list(prev_items), True, streak + 1


def apply_local_delta(server_items, start_items, current_items, id_key="todo_id"):
    """服务端列表为准，但保留「这次拉取期间」本地刚做的增 / 删 / 改。

    不保留的话，进行中的全量刷新会用拉取开始时的旧列表把刚勾完的待办盖回去。
    """
    def ident(t):
        return str(t.get(id_key) or "")

    start_by = {ident(t): t for t in _dicts(start_items) if ident(t)}
    cur_by = {ident(t): t for t in _dicts(current_items) if ident(t)}
    deleted = set(start_by) - set(cur_by)
    edited = {}
    for i, t in cur_by.items():
        old = start_by.get(i)
        if old is not None and t != old:
            edited[i] = t
    added = [t for i, t in cur_by.items() if i not in start_by]

    out = []
    seen = set()
    for t in _dicts(server_items):
        i = ident(t)
        if i and (i in deleted or i in seen):
            continue
        if i and i in edited:
            out.append(edited[i])
        else:
            out.append(t)
        if i:
            seen.add(i)
    for i, t in edited.items():
        if i not in seen:
            out.insert(0, t)
            seen.add(i)
    for t in added:
        i = ident(t)
        if i and i not in seen:
            out.insert(0, t)
            seen.add(i)
    return out


def choose_untrusted(decided, current, prev_is_demo, prev_existed):
    """接口没给出可信结果时，用磁盘上现在的内容（含拉取期间的本地修改）。

    示例数据不能留：失败时按原口径换成空，避免假日程冒充。
    """
    if prev_is_demo or (not prev_existed and not current):
        return list(decided or [])
    return _dicts(current)


def insert_created_todo(payload, new_todo):
    """把刚建成功的待办合并进快照。文件不存在才新建；绝不把坏文件换成空日程。"""
    if not payload:
        now = new_todo.get("update_time") or ""
        payload = {
            "schedules": [], "todos": [], "errors": [], "demo": False,
            "schedules_ok": False, "todos_ok": True, "generated_at": now,
            "widget_todo_ids": [], "empty_streak": {},
        }
    todos = _dicts(payload.get("todos"))
    tid = new_todo.get("todo_id") or ""
    todos = [t for t in todos if (t.get("todo_id") or "") != tid]
    todos.insert(0, new_todo)
    payload["todos"] = todos
    payload["generated_at"] = new_todo.get("update_time") or payload.get("generated_at") or ""
    streak = payload.get("empty_streak")
    if not isinstance(streak, dict):
        streak = {}
    streak["待办"] = 0
    payload["empty_streak"] = streak
    return remember_widget_id(payload, tid)


def guard_empty(fetch_fn, prev_items, prev_is_demo, module, streak=0):
    """空结果保护。见 empty_decision。module 只用于调用处记日志，判定不看它。"""
    items = fetch_fn()
    if not items and prev_items and not prev_is_demo:
        time.sleep(1.5)
        items = fetch_fn()
    return empty_decision(items, prev_items, prev_is_demo, streak)


def _streak_of(payload, module):
    raw = payload.get("empty_streak") if isinstance(payload, dict) else None
    if not isinstance(raw, dict):
        return 0
    try:
        return int(raw.get(module) or 0)
    except (TypeError, ValueError):
        return 0


def main():
    now = datetime.now()
    # 服务端限定「前后 30 天」，贴边（含时分秒越界）会静默返回空列表，故收紧到 29 天
    begin_dt = (now - timedelta(days=29)).replace(hour=0, minute=0, second=0, microsecond=0)
    end_dt = (now + timedelta(days=29)).replace(hour=23, minute=59, second=59, microsecond=0)

    prev, prev_existed, prev_ok = read_snapshot()
    if prev_existed and not prev_ok:
        print()
        print("!! 本地 data.json 无法读取，已停止刷新以免覆盖坏文件")
        return 2
    prev = prev or {}
    prev_is_demo = bool(prev.get("demo"))
    start_schedules = _dicts(prev.get("schedules"))
    start_todos = _dicts(prev.get("todos"))
    sched_streak = _streak_of(prev, "日程")
    todo_streak = _streak_of(prev, "待办")
    errors = []

    # 日程
    try:
        schedules, sched_stale, sched_streak = guard_empty(
            lambda: fetch_schedules(begin_dt, end_dt),
            start_schedules, prev_is_demo, "日程", sched_streak)
        sched_ok = not sched_stale
        if sched_stale:
            errors.append({"module": "日程", "code": "EMPTY_RESULT",
                           "message": "日程接口返回空列表，已沿用上次数据（再空一次才会清掉）",
                           "help": "", "url": "", "stale": True})
        elif not schedules and start_schedules and not prev_is_demo:
            print("日程连续两次为空，已确认并更新")
    except WecomError as e:
        # 上次是示例数据时一律不沿用，避免假数据冒充真实日程
        schedules = [] if prev_is_demo else list(start_schedules)
        sched_ok = False
        errors.append({"module": "日程", "code": str(e.errcode), "message": str(e),
                       "help": e.help_message, "url": e.auth_url, "stale": bool(schedules)})

    # 待办
    try:
        todos, todo_stale, todo_streak = guard_empty(
            fetch_todos, start_todos, prev_is_demo, "待办", todo_streak)
        todo_ok = not todo_stale
        if todo_stale:
            errors.append({"module": "待办", "code": "EMPTY_RESULT",
                           "message": "待办接口返回空列表，已沿用上次数据（再空一次才会清掉）",
                           "help": "", "url": "", "stale": True})
        elif not todos and start_todos and not prev_is_demo:
            print("待办连续两次为空，已确认并更新")
    except WecomError as e:
        todos = [] if prev_is_demo else list(start_todos)
        todo_ok = False
        errors.append({"module": "待办", "code": str(e.errcode), "message": str(e),
                       "help": e.help_message, "url": e.auth_url, "stale": bool(todos)})

    # 两个模块一起从有数据变成空，可能是 CLI 会话异常。保留快照，直到至少一个恢复。
    if (not prev_is_demo and start_schedules and start_todos
            and all(e["code"] == "EMPTY_RESULT" for e in errors)
            and (not sched_ok or not schedules) and (not todo_ok or not todos)
            and os.environ.get("WECAL_CONFIRM_EMPTY") != "1"):
        errors.clear()
        sched_streak = todo_streak = 1
        sched_ok = todo_ok = False
        schedules, todos = start_schedules, start_todos
        errors.append({"module": "日程和待办", "code": "EMPTY_RESULT",
                       "message": "日程和待办同时为空，已保留上次数据，请检查企微授权",
                       "help": "", "url": "", "stale": True})

    # 即使首次同步失败也保存错误和授权入口。已有内容在锁内从最新快照保留。

    def build(current):
        # 提交时再读一遍磁盘：拉取往往要几十秒，期间新建 / 改期 / 删除不能被旧列表盖掉。
        cur_sched = _dicts(current.get("schedules"))
        cur_todos = _dicts(current.get("todos"))
        if sched_ok:
            final_sched = list(schedules)
        else:
            final_sched = choose_untrusted(schedules, cur_sched, prev_is_demo, prev_existed)
        if todo_ok:
            final_todos = apply_local_delta(todos, start_todos, cur_todos)
        else:
            final_todos = choose_untrusted(todos, cur_todos, prev_is_demo, prev_existed)
        ids = widget_id_set(prev) | widget_id_set(current) | widget_id_set({"todos": final_todos})
        stamp_widget_source(final_todos, ids)
        return {
            "generated_at": now.strftime(TIME_FMT),
            "range_begin": begin_dt.strftime("%Y-%m-%d"),
            "range_end": end_dt.strftime("%Y-%m-%d"),
            "demo": False,
            "schedules_ok": sched_ok,
            "todos_ok": todo_ok,
            "schedules": final_sched,
            "todos": final_todos,
            "errors": errors,
            "prev_generated_at": prev.get("generated_at", ""),
            "widget_todo_ids": prune_widget_ids(ids, final_todos),
            "empty_streak": {"日程": sched_streak, "待办": todo_streak},
        }

    try:
        written = locked_update(build)
    except SnapshotError as e:
        print()
        print("!! %s" % e)
        return 2

    schedules = (written or {}).get("schedules") or []
    todos = (written or {}).get("todos") or []
    print("写入 %s" % OUT_PATH)
    print("日程 %d 条 (%s) | 待办 %d 条 (%s)" % (
        len(schedules), "成功" if sched_ok else "失败-沿用旧数据",
        len(todos), "成功" if todo_ok else "失败-沿用旧数据"))
    for e in errors:
        print("!! %s: %s" % (e["module"], e["message"]))
        if e.get("url"):
            print("   授权地址: %s" % e["url"])
    return 0 if not errors else 2


def net_env_selftest():
    """WECAL_NET_ENV_TEST=1：不联网，只验「子进程环境里不许带代理」这条规矩。
    踩过的坑：GUI 会话被 launchctl setenv 注入 http(s)_proxy=127.0.0.1:9098，云梯一没开，
    书办的每一次读写都在 0.1 秒内失败（893101 error sending request）。"""
    ok = fail = 0

    def check(name, cond):
        nonlocal ok, fail
        if cond:
            ok += 1
            print("  ✓ %s" % name)
        else:
            fail += 1
            print("  ✗ %s" % name)

    saved = dict(os.environ)

    def restore():
        os.environ.clear()
        os.environ.update(saved)

    try:
        os.environ["http_proxy"] = os.environ["https_proxy"] = "http://127.0.0.1:9098"
        os.environ["HTTPS_PROXY"] = "http://127.0.0.1:9098"
        os.environ["ALL_PROXY"] = "http://127.0.0.1:9098"
        os.environ.pop("WECOM_CLI_KEEP_PROXY", None)
        _cli_cache["proxy_off"] = None
        env = _cli_env()
        low = {k.lower() for k in env}
        check("默认摘掉 http/https/all 代理（大小写都摘）",
              not ({"http_proxy", "https_proxy", "all_proxy"} & low))
        check("摘过代理时补一道 NO_PROXY=*", env.get("NO_PROXY") == "*" and env.get("no_proxy") == "*")
        check("记下方才摘掉的代理（出错时写进提示）",
              _cli_cache["proxy_off"] == "http://127.0.0.1:9098")
        check("PATH 仍然补全（别把老坑改回来）",
              os.path.expanduser("~/.workbuddy/binaries/node/cli-connector-packages/bin")
              in env.get("PATH", ""))
        os.environ["WECOM_CLI_KEEP_PROXY"] = "1"
        env2 = _cli_env()
        check("WECOM_CLI_KEEP_PROXY=1 时原样保留（企业内网出口留的口子）",
              env2.get("https_proxy") == "http://127.0.0.1:9098")
        restore()
        # 清到「真的没有代理」：连 NO_PROXY 一起清。
        # 只清代理、不清 NO_PROXY 的话，本机这种形态（launchctl 注入了 58 个国内域名的
        # NO_PROXY，共 139 条）会让这条永远红 —— 红的原因不是代码多加了什么，
        # 而是环境里本来就带着这份名单。
        for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY",
                  "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy",
                  "WECOM_CLI_KEEP_PROXY"):
            os.environ.pop(k, None)
        env3 = _cli_env()
        check("环境本来没代理时不乱加 NO_PROXY",
              "NO_PROXY" not in env3 and "no_proxy" not in env3)
        # 本机常态的另一种组合：没有代理，但有 NO_PROXY 名单。
        # 这份名单留着无害（没有代理，它不起作用），但绝不能被改成 * ——
        # 改成 * 就等于把「按域名分流」这件事抹掉了，日后真配了代理会全直连。
        os.environ["NO_PROXY"] = ".fit2cloud.cn,.qq.com"
        env4 = _cli_env()
        check("环境自带 NO_PROXY 而没代理时原样留着，不覆盖成 *",
              env4.get("NO_PROXY") == ".fit2cloud.cn,.qq.com")
    finally:
        restore()

    print("净环境自检 %d 通过 / %d 失败" % (ok, fail))
    return 0 if fail == 0 else 1


def todo_sync_selftest():
    """WECAL_TODO_SYNC_TEST=1：不联网。验空列表确认、拉取期间的本地改动、排序、重复日程去重、坏文件不覆盖。"""
    import tempfile
    global OUT_PATH, DATA_DIR
    ok = fail = 0

    def check(name, cond):
        nonlocal ok, fail
        if cond:
            ok += 1
            print("  ✓ %s" % name)
        else:
            fail += 1
            print("  ✗ %s" % name)

    kept, stale, streak = empty_decision([], [{"todo_id": "a"}], False, 0)
    check("第一次空列表沿用旧数据并记一笔", stale and streak == 1 and len(kept) == 1)
    cleared, stale2, streak2 = empty_decision([], [{"todo_id": "a"}], False, 1)
    check("连续第二次空列表才接受为空", (not stale2) and streak2 == 0 and cleared == [])
    back, stale3, streak3 = empty_decision([{"todo_id": "b"}], [{"todo_id": "a"}], False, 1)
    check("一旦取到数据就把空列表计数清掉", (not stale3) and streak3 == 0 and back[0]["todo_id"] == "b")
    demo_items, demo_stale, _ = empty_decision([], [{"title": "假"}], True, 0)
    check("示例数据不会因为空列表被留住", demo_items == [] and not demo_stale)

    start = [
        {"todo_id": "a", "title": "旧", "update_time": "t0"},
        {"todo_id": "b", "title": "留", "update_time": "t0"},
    ]
    current = [
        {"todo_id": "b", "title": "改过", "update_time": "t1"},
        {"todo_id": "c", "title": "新建", "update_time": "t1"},
    ]
    server = [
        {"todo_id": "a", "title": "旧", "update_time": "t0"},
        {"todo_id": "b", "title": "旧", "update_time": "t0"},
        {"todo_id": "d", "title": "手机上加的", "update_time": "t2"},
    ]
    merged = apply_local_delta(server, start, current)
    ids = [t["todo_id"] for t in merged]
    by = {t["todo_id"]: t["title"] for t in merged}
    check("拉取期间删掉的不会被刷新复活", "a" not in ids)
    check("拉取期间改过的标题留下来", by.get("b") == "改过")
    check("拉取期间新建的还在", by.get("c") == "新建")
    check("服务端新出现的也在", by.get("d") == "手机上加的")
    check("合并后没有重复 id", len(ids) == len(set(ids)))

    phone = apply_local_delta(
        [{"todo_id": "a", "title": "手机改的"}],
        [{"todo_id": "a", "title": "旧"}],
        [{"todo_id": "a", "title": "旧"}],
    )
    check("本地没动过时以服务端为准", phone[0]["title"] == "手机改的")

    kept_done = apply_local_delta(
        [{"todo_id": "fin1", "title": "自检", "status": "proceed", "user_status": "accept"}],
        [{"todo_id": "fin1", "title": "自检", "status": "proceed", "user_status": "accept"}],
        [{"todo_id": "fin1", "title": "自检", "status": "finished", "user_status": "finished"}],
    )
    check("拉取期间标完成的，服务端这份还是进行中也留着完成",
          len(kept_done) == 1 and kept_done[0].get("status") == "finished"
          and kept_done[0].get("user_status") == "finished")

    occurrences = []
    sink = {}
    for begin in ("2026-12-01 09:00:00", "2026-12-08 09:00:00", "2026-12-01 09:00:00"):
        item = {"schedule_id": "same", "begin_time": begin, "subject": "周会"}
        sink[schedule_key(item)] = item
    occurrences = list(sink)
    check("重复日程按「id + 开始时间」留住每一场", len(occurrences) == 2)

    ordered = sort_open_todos([
        {"title": "无", "deadline": "", "deadline_type": "", "update_time": "2026-12-01 00:00:00"},
        {"title": "无新", "deadline": "", "deadline_type": "", "update_time": "2026-12-03 00:00:00"},
        {"title": "只标日期", "deadline": "2026-12-05", "deadline_type": "date", "update_time": ""},
        {"title": "下午", "deadline": "2026-12-05 15:00:00", "deadline_type": "datetime", "update_time": ""},
        {"title": "上午", "deadline": "2026-12-05 09:00:00", "deadline_type": "datetime", "update_time": ""},
        {"title": "更早一天", "deadline": "2026-12-04 18:00:00", "deadline_type": "datetime", "update_time": ""},
    ])
    check("进行中按截止时刻排，只标日期排在当天时刻后面，无截止垫底且新的在前",
          [t["title"] for t in ordered] == ["更早一天", "上午", "下午", "只标日期", "无新", "无"])

    stamped = {"todos": [{"todo_id": "w1", "title": "x", "source": "", "creator": "张三的机器人"}],
               "widget_todo_ids": ["w2"]}
    ids = widget_id_set(stamped)
    todos = [
        {"todo_id": "w1", "title": "x", "source": "", "creator": "张三的机器人"},
        {"todo_id": "w2", "title": "y", "source": "", "creator": ""},
        {"todo_id": "w3", "title": "z", "source": "", "creator": "李四"},
    ]
    stamp_widget_source(todos, ids)
    check("机器人创建或已记下的 id 刷新后仍标成桌面小组件",
          todos[0]["source"] == WIDGET_SOURCE and todos[1]["source"] == WIDGET_SOURCE
          and todos[2]["source"] == "")
    check("已经不在列表里的 id 不再记住", prune_widget_ids(ids, todos) == ["w1", "w2"])

    disk = choose_untrusted(
        [{"todo_id": "a", "title": "拉取开始时"}],
        [{"todo_id": "b", "title": "期间改过"}],
        False, True)
    check("接口不可信时用磁盘上的新内容，不退回拉取开始时的快照",
          len(disk) == 1 and disk[0]["todo_id"] == "b")
    demo_disk = choose_untrusted([], [{"title": "示例"}], True, True)
    check("示例数据在失败时不沿用", demo_disk == [])

    tmp = tempfile.mkdtemp(prefix="shuban-sync-")
    old_out, old_dir = OUT_PATH, DATA_DIR
    try:
        DATA_DIR = tmp
        OUT_PATH = os.path.join(tmp, "data.json")
        with open(OUT_PATH, "w", encoding="utf-8") as f:
            f.write("{这不是 json")
        before = open(OUT_PATH, "r", encoding="utf-8").read()
        raised = False
        try:
            locked_update(lambda p: insert_created_todo(p, {
                "todo_id": "n1", "title": "不该写进去", "update_time": "2026-12-05 00:00:00"}))
        except SnapshotError:
            raised = True
        after = open(OUT_PATH, "r", encoding="utf-8").read()
        check("快照损坏时拒绝覆盖（日程不会被空文件换掉）", raised and after == before)

        os.unlink(OUT_PATH)
        locked_update(lambda p: insert_created_todo(p, {
            "todo_id": "n1", "title": "第一条", "source": WIDGET_SOURCE,
            "deadline": "", "update_time": "2026-12-05 10:00:00"}))
        locked_update(lambda p: insert_created_todo(p, {
            "todo_id": "n2", "title": "第二条", "source": WIDGET_SOURCE,
            "deadline": "2026-12-06 09:00:00", "update_time": "2026-12-05 11:00:00"}))
        saved = load_previous()
        saved_ids = [t.get("todo_id") for t in saved.get("todos") or []]
        check("连续两次写入都在，不会互相盖掉", saved_ids[:2] == ["n2", "n1"])
        check("新建的 id 被记住，刷新后仍算小组件创建",
              "n1" in (saved.get("widget_todo_ids") or []) and "n2" in (saved.get("widget_todo_ids") or []))
        check("新建不会把不存在的日程编成一份空成功", saved.get("schedules_ok") is False)
    finally:
        OUT_PATH, DATA_DIR = old_out, old_dir
        shutil.rmtree(tmp, ignore_errors=True)

    print("待办同步自检 %d 通过 / %d 失败" % (ok, fail))
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    if os.environ.get("WECAL_NET_ENV_TEST") == "1":
        sys.exit(net_env_selftest())
    if os.environ.get("WECAL_TODO_SYNC_TEST") == "1":
        sys.exit(todo_sync_selftest())
    sys.exit(main())
