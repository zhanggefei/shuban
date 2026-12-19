#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
从桌面小组件编辑企业微信待办：标记完成 / 修改截止时间 / 重新打开。

用法：
    edit_todo.py finish   <todo_id> [all]
    edit_todo.py deadline <todo_id> <YYYY-MM-DD | "YYYY-MM-DD HH:MM:SS" | none>
    edit_todo.py reopen   <todo_id>
    edit_todo.py rename   <todo_id> <新标题>
    edit_todo.py delete   <todo_id>

关于 reopen：企业微信的待办完成是**单向不可逆**的，实测三条路全封死
    finish 传 finished_all=false -> 「待办已被完成过」
    update 传 status / user_status -> 「存在未知字段」
所以「恢复到未完成」只能按原标题、原截止时间新建一条未完成的待办，
再把那条已完成的删掉（先建新、后删旧：顺序反过来一旦新建失败就把数据弄丢了）。
代价是它变成一条全新待办，完成时间与参与人历史不保留。

成功后乐观合并进 data.json，小组件 3 秒内自动刷新显示，不必等全量刷新。
失败时把企业微信的原始原因打出来（例如 860024 仅待办创建者可更新），
供小组件在底部状态栏直接展示，不做任何粉饰。

例外：finish 回来的原因里若是「待办已被完成过」，表示服务器上已经是完成态
（本地列表可能还停在授权过期之前）。这不是失败，本地快照照样标完成，
否则界面会先乐观勾上、再被回滚，这条又出现在进行中。
"""

import json
import os
import re
import sys
from datetime import datetime

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

from fetch_data import (  # noqa: E402
    TIME_FMT, SnapshotError, WecomError, locked_update, read_snapshot,
    remember_widget_id, run_cli,
)

# 改标题/删除同样受「仅创建者可改」限制（实测 860024），
# 所以这两项只对小组件（机器人）建的待办有效。

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
DT_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}(:\d{2})?$")

# 企微 finish 在「这条已经完成」时的原话。可能在条目 errmsg、嵌套 error.message，
# 或顶层 errmsg 里，有时前面还带错误码。只认这一句，避免把「完成失败」之类误当成已完成。
ALREADY_FINISHED_MSG = "待办已被完成过"


def api_error(res):
    """企业微信的错误有两种形态：顶层 errcode，或嵌套的 error 对象。"""
    err = res.get("error")
    if isinstance(err, dict):
        code = err.get("code")
        msg = (err.get("message") or "").split(" (callid")[0].strip()
        return "%s%s" % (("%s " % code) if code else "", msg or "接口返回错误")
    return None


def load_payload():
    payload, existed, ok = read_snapshot()
    if not ok or not existed:
        return None
    return payload


def _write_local(mutator):
    """锁内改快照。损坏的文件不覆盖；调用方负责把这句话告诉界面。"""
    try:
        locked_update(mutator)
        return ""
    except SnapshotError as e:
        return str(e)


def patch_local(todo_id, changes):
    """把改动合进本地 data.json；找不到对应条目就什么都不做（下次全量刷新会校准）。"""
    now = datetime.now().strftime(TIME_FMT)

    def mutator(payload):
        todos = payload.get("todos") or []
        hit = False
        for t in todos:
            if isinstance(t, dict) and t.get("todo_id") == todo_id:
                t.update(changes)
                t["update_time"] = now
                hit = True
        if not hit:
            return None
        payload["todos"] = todos
        payload["generated_at"] = now
        return payload

    return _write_local(mutator)


def says_already_finished(text):
    """这句话表示服务器上已经是完成态，不是「这次没勾上」。"""
    return ALREADY_FINISHED_MSG in (text or "")


def _store_finished(todo_id, finished_all, already=False):
    """把本地这条标成已完成。快照写不上时说清楚，别假装界面已经对齐。"""
    changes = {"user_status": "finished"}
    if finished_all:
        changes["status"] = "finished"
    err = patch_local(todo_id, changes)
    if not err:
        return 0
    if already:
        print("企业微信里这条已经完成，但本地快照没写上：%s。点 ↻ 刷新即可对齐" % err)
    else:
        print("企业微信已标完成，但本地快照没写上：%s。点 ↻ 刷新即可对齐" % err)
    return 1


def do_finish(todo_id, finished_all):
    body = {"items": [{"todo_id": todo_id, "finished_all": bool(finished_all)}]}
    try:
        res = run_cli(["todo", "finish", "--json", json.dumps(body, ensure_ascii=False)])
    except WecomError as e:
        # errmsg 本身，或带上错误码之后的整句，都认。help_message 不参与，免得说明文字误伤。
        if says_already_finished(getattr(e, "errmsg", "") or "") or says_already_finished(str(e)):
            return _store_finished(todo_id, finished_all, already=True)
        print("企业微信未接受：%s" % e)
        return 1

    reason = api_error(res)
    if reason:
        if says_already_finished(reason):
            return _store_finished(todo_id, finished_all, already=True)
        print("企业微信未接受：%s" % reason)
        return 1

    items = res.get("items") or []
    r = items[0] if items else {}
    if not r.get("success"):
        msg = r.get("errmsg") or "未知错误"
        if says_already_finished(msg):
            return _store_finished(todo_id, finished_all, already=True)
        print("企业微信未接受：%s" % msg)
        return 1

    # finished_all=True 表示整体完成；否则只完成自己那份，
    # 但对他本人的待办而言效果一样：这条待办在他列表里就是做完了
    return _store_finished(todo_id, finished_all, already=False)


def do_deadline(todo_id, value):
    if value in ("none", "none-", "", "无"):
        deadline = {"type": "date", "value": ""}
        local = {"deadline": "", "deadline_type": "", "date": ""}
        tip = "已清除截止时间"
    elif DATE_RE.match(value):
        deadline = {"type": "date", "value": value}
        local = {"deadline": value, "deadline_type": "date", "date": value}
        tip = "已改到 " + value
    elif DT_RE.match(value):
        v = value if len(value) == 19 else value + ":00"
        deadline = {"type": "datetime", "value": v}
        local = {"deadline": v, "deadline_type": "datetime", "date": v[:10]}
        tip = "已改到 " + v[:16]
    else:
        print("时间格式不对：%s（要 YYYY-MM-DD 或 YYYY-MM-DD HH:MM，或 none）" % value)
        return 2

    body = {"items": [{"todo_id": todo_id, "deadline": deadline}]}
    try:
        res = run_cli(["todo", "update", "--json",
                       json.dumps(body, ensure_ascii=False)])
    except WecomError as e:
        print("企业微信未接受：%s" % e)
        return 1

    e = api_error(res)
    if e:
        print("企业微信未接受：%s" % e)
        return 1

    items = res.get("items") or []
    r = items[0] if items else {}
    if not r.get("success"):
        print("企业微信未接受：%s" % (r.get("errmsg") or "未知错误"))
        return 1

    err = patch_local(todo_id, local)
    if err:
        print("企业微信已改时间，但本地快照没写上：%s。点 ↻ 刷新即可对齐" % err)
        return 1
    print(tip)
    return 0


def find_local(todo_id):
    payload = load_payload()
    if not payload:
        return None
    for t in (payload.get("todos") or []):
        if t.get("todo_id") == todo_id:
            return t
    return None


def replace_local(old_todo_id, new_todo, drop_old=True):
    """本地把已完成那条换成新建的那条（乐观合并，随后仍会有一次全量刷新校准）。

    drop_old=False：旧的已完成记录在企微里没删掉，本地也留着，界面上才能看见重复。
    """
    now = datetime.now().strftime(TIME_FMT)

    def mutator(payload):
        todos = [t for t in (payload.get("todos") or []) if isinstance(t, dict)]
        new_id = new_todo.get("todo_id") or ""
        todos = [t for t in todos if (t.get("todo_id") or "") != new_id]
        if drop_old:
            todos = [t for t in todos if t.get("todo_id") != old_todo_id]
        todos.insert(0, new_todo)
        payload["todos"] = todos
        payload["generated_at"] = now
        remember_widget_id(payload, new_id)
        if drop_old:
            ids = [i for i in (payload.get("widget_todo_ids") or []) if i != old_todo_id]
            payload["widget_todo_ids"] = ids
        return payload

    return _write_local(mutator)


def bot_created(item):
    """这条待办是不是机器人（也就是小组件）建的。

    企微对接口创建的待办不返回 source，全量刷新后本地那条 "桌面小组件" 标记会被空值覆盖，
    所以只能再认一遍创建者名（机器人固定叫「XX的机器人」）。
    """
    return (item.get("source") or "") == "桌面小组件" or (item.get("creator") or "").endswith("机器人")


def do_reopen(todo_id):
    old = find_local(todo_id)
    if old is None:
        print("本地没有这条待办，点 ↻ 刷新后再试")
        return 2
    if not bot_created(old):
        print("企业微信限制：只有创建者能删，这条是「%s」建的，需到企微客户端处理"
              % (old.get("creator") or "企微客户端"))
        return 3

    title = (old.get("title") or "").strip()
    if not title:
        print("这条待办没有标题，无法重建")
        return 2

    item = {"title": title}
    desc = (old.get("description") or "").strip()
    if desc:
        item["description"] = desc
    d_type = old.get("deadline_type") or ""
    d_value = (old.get("deadline") or "").strip()
    if d_value and d_type in ("date", "datetime"):
        if d_value[:10] < datetime.now().strftime("%Y-%m-%d"):
            # 已经过期的一律降级成「只有日期」：带一个过去的时刻容易让企微当场弹提醒
            item["deadline"] = {"type": "date", "value": d_value[:10]}
        elif d_type == "datetime":
            item["deadline"] = {"type": "datetime", "value": d_value}
        else:
            item["deadline"] = {"type": "date", "value": d_value[:10]}

    # 1) 先建新的未完成待办
    try:
        res = run_cli(["todo", "create", "--json",
                       json.dumps({"items": [item]}, ensure_ascii=False)])
    except WecomError as e:
        print("重新打开失败（新建未成功，原记录未动）：%s" % e)
        return 1
    if api_error(res):
        print("重新打开失败（新建未成功，原记录未动）：%s" % api_error(res))
        return 1
    r = (res.get("items") or [{}])[0]
    if not r.get("success"):
        print("重新打开失败（新建未成功，原记录未动）：%s" % (r.get("errmsg") or "未知错误"))
        return 1

    now = datetime.now().strftime(TIME_FMT)
    new_dl = item.get("deadline") or {}
    new_value = (new_dl.get("value") or "").strip()
    new_type = (new_dl.get("type") or "").strip()
    new_todo = {
        "todo_id": r.get("todo_id") or "",
        "title": title,
        "status": "proceed",
        "user_status": "accept",
        "deadline": new_value,
        "deadline_type": new_type,
        "date": new_value[:10],
        "creator": old.get("creator") or "",
        "followers": [],
        "source": "桌面小组件",
        "description": desc,
        "create_time": now,
        "update_time": now,
    }

    # 2) 再删旧的已完成记录；删不掉也不能装作成功，否则会留下两条同名待办
    del_msg = ""
    try:
        dres = run_cli(["todo", "delete", "--json",
                        json.dumps({"items": [{"todo_id": todo_id}]}, ensure_ascii=False)])
    except WecomError as e:
        dres = None
        del_msg = str(e)
    else:
        e = api_error(dres)
        dr = (dres.get("items") or [{}])[0]
        if e:
            del_msg = e
        elif not dr.get("success"):
            del_msg = dr.get("errmsg") or "删除失败"

    if del_msg:
        # 旧条目必须留下：企微里它还在，本地若先删掉，刷新前会以为已经只剩一条
        err = replace_local(todo_id, new_todo, drop_old=False)
        if err:
            print("已在企业微信新建未完成的「%s」，但本地快照没写上：%s。点 ↻ 刷新即可对齐" % (title, err))
            return 1
        print("已新建未完成的「%s」，但旧的已完成记录没删掉：%s（企微里会短暂出现两条同名待办）"
              % (title, del_msg))
        return 0

    err = replace_local(todo_id, new_todo, drop_old=True)
    if err:
        print("已重新打开，但本地快照没写上：%s。点 ↻ 刷新即可对齐" % err)
        return 1
    if new_value and new_value[:10] < datetime.now().strftime("%Y-%m-%d"):
        print("已重新打开 · 原截止 %s 已过，会显示逾期" % new_value[:10])
    else:
        print("已重新打开" + (" · 截止 " + new_value[:16] if new_value else ""))
    return 0


def do_rename(todo_id, title):
    """改标题。企微 update 接口的物品字段都是可选的，只传 title 即可（实测通过）。"""
    title = (title or "").strip()
    if not title:
        print("标题不能为空")
        return 2
    if len(title) > 200:
        print("标题太长了（企业微信限制 200 字以内）")
        return 2

    body = {"items": [{"todo_id": todo_id, "title": title}]}
    try:
        res = run_cli(["todo", "update", "--json", json.dumps(body, ensure_ascii=False)])
    except WecomError as e:
        print("企业微信未接受：%s" % e)
        return 1

    e = api_error(res)
    if e:
        print("企业微信未接受：%s" % e)
        return 1

    items = res.get("items") or []
    r = items[0] if items else {}
    if not r.get("success"):
        print("企业微信未接受：%s" % (r.get("errmsg") or "未知错误"))
        return 1

    err = patch_local(todo_id, {"title": title})
    if err:
        print("企业微信已改名，但本地快照没写上：%s。点 ↻ 刷新即可对齐" % err)
        return 1
    print("已改名为「%s」" % title)
    return 0


def drop_local(todo_id):
    now = datetime.now().strftime(TIME_FMT)

    def mutator(payload):
        todos = [t for t in (payload.get("todos") or [])
                 if isinstance(t, dict) and t.get("todo_id") != todo_id]
        payload["todos"] = todos
        payload["generated_at"] = now
        ids = [i for i in (payload.get("widget_todo_ids") or []) if i != todo_id]
        payload["widget_todo_ids"] = ids
        return payload

    return _write_local(mutator)


def do_delete(todo_id):
    """删除待办。企微同样只允许创建者删（860024 的另一种触发场景）。"""
    body = {"items": [{"todo_id": todo_id}]}
    try:
        res = run_cli(["todo", "delete", "--json", json.dumps(body, ensure_ascii=False)])
    except WecomError as e:
        print("企业微信未接受：%s" % e)
        return 1

    e = api_error(res)
    if e:
        print("企业微信未接受：%s" % e)
        return 1

    items = res.get("items") or []
    r = items[0] if items else {}
    if not r.get("success"):
        print("企业微信未接受：%s" % (r.get("errmsg") or "未知错误"))
        return 1

    err = drop_local(todo_id)
    if err:
        print("企业微信已删除，但本地快照没写上：%s。点 ↻ 刷新即可对齐" % err)
        return 1
    print("已从企业微信和小组件里删除")
    return 0


def main():
    if len(sys.argv) < 3:
        print("用法: edit_todo.py finish <todo_id> [all] | deadline <todo_id> <日期|时间|none>"
              " | reopen <todo_id> | rename <todo_id> <新标题> | delete <todo_id>")
        return 2

    action, todo_id = sys.argv[1].strip(), sys.argv[2].strip()
    if not todo_id:
        print("缺少 todo_id：这条待办没有企业微信 ID，请点一次「刷新」后再试")
        return 2

    if action == "finish":
        return do_finish(todo_id, (sys.argv[3].strip() == "all") if len(sys.argv) > 3 else False)
    if action == "deadline":
        if len(sys.argv) < 4:
            print("缺少截止时间")
            return 2
        return do_deadline(todo_id, sys.argv[3].strip())
    if action == "reopen":
        return do_reopen(todo_id)
    if action == "rename":
        if len(sys.argv) < 4:
            print("缺少新标题")
            return 2
        return do_rename(todo_id, sys.argv[3])
    if action == "delete":
        return do_delete(todo_id)

    print("未知操作：%s" % action)
    return 2


def finish_already_selftest():
    """WECAL_TODO_FINISH_TEST=1：不联网。企微说「待办已被完成过」时本地要标完成，别的失败仍回滚。"""
    import io
    import shutil
    import tempfile
    from contextlib import redirect_stdout

    import fetch_data

    global run_cli
    ok = fail = 0

    def check(name, cond):
        nonlocal ok, fail
        if cond:
            ok += 1
            print("  ✓ %s" % name)
        else:
            fail += 1
            print("  ✗ %s" % name)

    def sample(tid):
        return {
            "todo_id": tid,
            "title": "自检待办",
            "status": "proceed",
            "user_status": "accept",
            "deadline": "2026-12-06",
            "deadline_type": "date",
            "date": "2026-12-06",
            "creator": "自检机器人",
            "source": "桌面小组件",
            "description": "",
        }

    def write_open(todo):
        os.makedirs(fetch_data.DATA_DIR, exist_ok=True)
        payload = {
            "generated_at": "2026-12-05 10:00:00",
            "demo": False,
            "schedules": [{"subject": "自检日程"}],
            "todos": [todo],
            "schedules_ok": True,
            "todos_ok": True,
            "errors": [],
        }
        with open(fetch_data.OUT_PATH, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)

    def use_cli(fn):
        global run_cli

        def wrapped(args, timeout=90):
            return fn(args)

        run_cli = wrapped

    def run_case(todo, responder, finished_all=True):
        write_open(todo)
        use_cli(responder)
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = do_finish(todo["todo_id"], finished_all)
        payload, _existed, good = read_snapshot()
        return rc, buf.getvalue(), payload if good else None

    def quiet_success(rc, text):
        text = (text or "").strip()
        # 和界面同一条口径：退出码 0，且没有一句不以「已」开头的输出，才不算失败。
        return rc == 0 and (text == "" or text.startswith("已")) and "企业微信未接受" not in text

    def aligned(payload, tid):
        if not payload:
            return False
        todos = payload.get("todos") or []
        if len(todos) != 1 or todos[0].get("todo_id") != tid:
            return False
        t = todos[0]
        return (t.get("status") == "finished" and t.get("user_status") == "finished"
                and t.get("title") == "自检待办" and t.get("deadline") == "2026-12-06"
                and payload.get("schedules") == [{"subject": "自检日程"}])

    def still_open(payload, tid):
        if not payload:
            return False
        todos = payload.get("todos") or []
        if len(todos) != 1:
            return False
        t = todos[0]
        return (t.get("todo_id") == tid and t.get("status") == "proceed"
                and t.get("user_status") == "accept" and t.get("title") == "自检待办")

    saved_cli = run_cli
    old_out, old_dir = fetch_data.OUT_PATH, fetch_data.DATA_DIR
    tmp = tempfile.mkdtemp(prefix="shuban-finish-")
    try:
        fetch_data.DATA_DIR = tmp
        fetch_data.OUT_PATH = os.path.join(tmp, "data.json")

        tid = "td_fake_done_1"
        seen = []

        def item_done(args):
            seen.append(args)
            return {"items": [{"success": False, "todo_id": tid, "errmsg": ALREADY_FINISHED_MSG}]}

        rc, text, payload = run_case(sample(tid), item_done)
        argv = seen[0] if seen else []
        body = argv[3] if len(argv) > 3 else ""
        check("条目说已经完成过：本地标完成，不报未接受，并且真的去调了完成",
              quiet_success(rc, text) and aligned(payload, tid)
              and argv[:3] == ["todo", "finish", "--json"]
              and tid in body and '"finished_all": true' in body)

        tid = "td_fake_done_2"
        rc, text, payload = run_case(sample(tid), lambda args: {
            "error": {"message": ALREADY_FINISHED_MSG},
        })
        check("嵌套 error 说已经完成过：同样标完成",
              quiet_success(rc, text) and aligned(payload, tid))

        tid = "td_fake_done_3"
        rc, text, payload = run_case(sample(tid), lambda args: {
            "error": {"code": "E_DONE", "message": ALREADY_FINISHED_MSG + " (callid=fake)"},
        })
        check("带错误码的同一句原话也标完成",
              quiet_success(rc, text) and aligned(payload, tid))

        tid = "td_fake_done_4"

        def raise_done(_args):
            raise WecomError("already_done", ALREADY_FINISHED_MSG)

        rc, text, payload = run_case(sample(tid), raise_done)
        check("接口异常里这句话：同样标完成",
              quiet_success(rc, text) and aligned(payload, tid))

        tid = "td_fake_open_1"
        rc, text, payload = run_case(sample(tid), lambda args: {
            "items": [{"success": False, "errmsg": "仅待办创建者可更新"}],
        })
        check("别的拒绝不改快照，原话照报",
              rc != 0 and still_open(payload, tid)
              and "企业微信未接受" in text and "仅待办创建者可更新" in text)

        tid = "td_fake_open_2"

        def raise_auth(_args):
            raise WecomError(850003, "权限未授予")

        rc, text, payload = run_case(sample(tid), raise_auth)
        check("权限过期不当成已经完成",
              rc != 0 and still_open(payload, tid) and "企业微信未接受" in text
              and "权限未授予" in text)

        tid = "td_fake_open_3"
        rc, text, payload = run_case(sample(tid), lambda args: {
            "items": [{"success": False, "errmsg": "完成失败"}],
        })
        check("只提到完成、不是那句原话的，仍当失败",
              rc != 0 and still_open(payload, tid) and "企业微信未接受" in text)

        tid = "td_fake_ok_1"
        rc, text, payload = run_case(sample(tid), lambda args: {
            "items": [{"success": True, "todo_id": tid}],
        })
        check("正常完成仍然写入已完成且不报错",
              quiet_success(rc, text) and aligned(payload, tid))

        tid = "td_fake_bad_1"
        os.makedirs(fetch_data.DATA_DIR, exist_ok=True)
        with open(fetch_data.OUT_PATH, "w", encoding="utf-8") as f:
            f.write("{这不是 json")
        before = open(fetch_data.OUT_PATH, "r", encoding="utf-8").read()
        use_cli(lambda args: {"items": [{"success": False, "errmsg": ALREADY_FINISHED_MSG}]})
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = do_finish(tid, True)
        after = open(fetch_data.OUT_PATH, "r", encoding="utf-8").read()
        bad_text = buf.getvalue()
        check("快照损坏时不覆盖，并说明已经完成但没写上",
              rc != 0 and after == before and "没写上" in bad_text and "已经完成" in bad_text)
    finally:
        run_cli = saved_cli
        fetch_data.OUT_PATH, fetch_data.DATA_DIR = old_out, old_dir
        shutil.rmtree(tmp, ignore_errors=True)

    print("完成态对齐自检 %d 通过 / %d 失败" % (ok, fail))
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    if os.environ.get("WECAL_TODO_FINISH_TEST") == "1":
        sys.exit(finish_already_selftest())
    sys.exit(main())
