import contextlib
import io
import os
import tempfile
import unittest
from unittest.mock import patch

import edit_todo
import fetch_data as sync


class SyncTest(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        folder = stack.enter_context(tempfile.TemporaryDirectory())
        stack.enter_context(patch.multiple(sync, DATA_DIR=folder,
                                           OUT_PATH=os.path.join(folder, "data.json")))
        stack.enter_context(patch.dict(os.environ, WECAL_CONFIRM_EMPTY="0"))
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        stack.enter_context(patch.object(sync.time, "sleep"))

    def test_empty_page(self):
        self.assertEqual(sync.checked_list({"items_count": 0}, "items"), [])
        for value in ({}, {"error": {}}, {"items_count": 1}, {"items": [None]}):
            with self.assertRaises(sync.WecomError):
                sync.checked_list(value, "items")

    def test_auth_on_first_sync(self):
        with patch.object(sync, "run_cli", side_effect=sync.WecomError(850003, "expired")):
            self.assertEqual(sync.main(), 2)
        errors = sync.read_snapshot()[0]["errors"]
        self.assertEqual([e["module"] for e in errors if e["code"] == "850003"], ["日程", "待办"])

    def test_both_empty_then_recover(self):
        sync.atomic_write({"todos": [{"todo_id": "t"}], "schedules": [{"subject": "s"}]})
        with patch.object(sync, "fetch_schedules", return_value=[]), \
                patch.object(sync, "fetch_todos", return_value=[]) as todos:
            for _ in range(4):
                self.assertEqual(sync.main(), 2)
                data = sync.read_snapshot()[0]
                self.assertTrue(data["todos"] and data["schedules"])
            todos.return_value = [{"todo_id": "new"}]
            sync.main()
            self.assertEqual(sync.read_snapshot()[0]["todos"][0]["todo_id"], "new")

    def test_finish_my_part(self):
        sync.atomic_write({"todos": [{"todo_id": "t", "status": "proceed"}]})
        with patch.object(edit_todo, "run_cli", return_value={"items": [{"success": True}]}) as cli:
            self.assertEqual(edit_todo.do_finish("t", False), 0)
            self.assertIn('"finished_all": false', cli.call_args[0][0][-1])
        todo = sync.read_snapshot()[0]["todos"][0]
        self.assertEqual((todo["status"], todo["user_status"]), ("proceed", "finished"))
