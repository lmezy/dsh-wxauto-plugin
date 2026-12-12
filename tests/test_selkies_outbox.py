import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/dsh-wxauto/scripts"))
from wx_selkies_bridge import BridgeError, WeChat, delivery_key, push_next


class Desktop(WeChat):
    def __init__(self, draft="", corrupt=False):
        self.draft = draft
        self.corrupt = corrupt
        self.selected = False
        self.rows = [("incoming", "test")]
        self.clicks = 0
        self.keys = []
        self.settings = {}
        self.send_button = {"bounds": {"x": 1, "y": 1, "w": 1, "h": 1},
                            "states": {"showing": True, "enabled": True}}

    def focused_draft(self):
        return {}, {"states": {"focused": True}}, self.draft

    def snapshot(self):
        return {}, {"text": self.draft, "states": {"focused": True}}, self.send_button, self.rows[:]

    def tool(self, name, **arguments):
        if name == "type":
            text = arguments["text"]
            if self.corrupt:
                text = text[:-1] + "错"
                self.corrupt = False
            self.draft += text
        else:
            key = arguments["keys"]
            self.keys.append(key)
            if key == "ctrl+a":
                self.selected = True
            if key == "BackSpace" and self.selected:
                self.draft = ""
                self.selected = False
            if key in ("Return", "ctrl+Return"):
                self.deliver()

    def click(self, rect, control):
        self.clicks += 1
        self.deliver()

    def deliver(self):
        self.rows.append(("outgoing", self.draft))
        self.draft = ""


class OutboxTests(unittest.TestCase):
    def test_quarantines_queued_reply_before_typing_any_line(self):
        with tempfile.TemporaryDirectory() as directory:
            outbox = Path(directory)
            item = outbox / "reply-a.json"
            payload = {"text": "正常的开场。\n<user_message>内部角色消息</user_message>"}
            item.write_text(json.dumps(payload), encoding="utf-8")
            desktop = Desktop()

            push_next(desktop, outbox)

            self.assertEqual(desktop.rows, [("incoming", "test")])
            self.assertEqual(desktop.draft, "")
            self.assertEqual(desktop.clicks, 0)
            self.assertFalse(item.exists())
            self.assertEqual(json.loads(item.with_suffix(".needs-review").read_text()), payload)

    def test_skips_standalone_html_breaks_without_changing_outbox_progress(self):
        with tempfile.TemporaryDirectory() as directory:
            outbox = Path(directory)
            item = outbox / "reply-a.json"
            item.write_text(json.dumps({"text": "第一句\n<br>\n第二句\n<BR /> <br/>"}),
                            encoding="utf-8")
            desktop = Desktop()
            state = item.with_suffix(".state.json")

            for index in (1, 2, 3):
                push_next(desktop, outbox)
                self.assertEqual(json.loads(state.read_text()), {"next": index})
            push_next(desktop, outbox)

            self.assertEqual(desktop.rows[1:], [("outgoing", "第一句"), ("outgoing", "第二句")])
            self.assertEqual(desktop.clicks, 2)
            self.assertFalse(item.exists())

    @patch("wx_selkies_bridge.time.sleep", return_value=None)
    def test_recovers_corrupt_cjk_chunk_before_sending(self, _):
        desktop = Desktop(corrupt=True)
        attempt = {}
        checkpoints = []
        text = "第一句要完整发送，不能少字。"
        self.assertTrue(desktop.send_line(text, attempt, lambda: checkpoints.append(copy.deepcopy(attempt))))
        self.assertEqual(desktop.rows[-1], ("outgoing", text))
        self.assertEqual(desktop.clicks, 1)
        self.assertEqual(desktop.keys, ["ctrl+a", "BackSpace"])
        self.assertTrue(any(c.get("discard") for c in checkpoints))
        self.assertEqual(checkpoints[-1]["stage"], "clicking")

    def test_user_draft_remains_untouched(self):
        desktop = Desktop(draft="我自己还没写完")
        with self.assertRaisesRegex(BridgeError, "contains a draft"):
            desktop.send_line("这是一条回复", {}, lambda: None)
        self.assertEqual(desktop.draft, "我自己还没写完")
        self.assertEqual(desktop.keys, [])
        self.assertEqual(desktop.clicks, 0)

    def test_completes_saved_prefix(self):
        text = "先前写完了一半"
        desktop = Desktop(draft=text[:4])
        attempt = {"text": text, "stage": "typing", "draft": text[:3], "target": text[:6]}
        self.assertTrue(desktop.send_line(text, attempt, lambda: None))
        self.assertEqual(desktop.rows[-1], ("outgoing", text))
        self.assertEqual(desktop.keys, [])

    def test_configured_typing_limit_batches_more_characters(self):
        desktop = Desktop()
        desktop.settings["typingDistinctLimit"] = 24
        text = "晚风吹过安静的街道。"

        with patch.object(desktop, "tool", wraps=desktop.tool) as tool:
            self.assertTrue(desktop.send_line(text))

        tool.assert_called_once_with("type", text=text)
        self.assertEqual(desktop.rows[-1], ("outgoing", text))

    def test_does_not_click_again_after_delivery_and_process_restart(self):
        text = "已经发过了"
        desktop = Desktop()
        attempt = {"text": text, "stage": "clicking", "before": [delivery_key(*desktop.rows[0])]}
        desktop.rows.append(("outgoing", text))
        self.assertTrue(desktop.send_line(text, attempt, lambda: None))
        self.assertEqual(desktop.clicks, 0)

    def test_configured_send_key_works_when_send_button_has_no_bounds(self):
        desktop = Desktop()
        desktop.settings["sendKey"] = "Return"
        desktop.send_button["bounds"] = None

        self.assertTrue(desktop.send_line("这句应当送达"))
        self.assertEqual(desktop.rows[-1], ("outgoing", "这句应当送达"))
        self.assertEqual(desktop.keys, ["Return"])
        self.assertEqual(desktop.clicks, 0)

    def test_missing_bounds_without_send_key_keeps_the_draft_pending(self):
        desktop = Desktop()
        desktop.send_button["bounds"] = None
        attempt = {}

        with self.assertRaisesRegex(BridgeError, "no screen bounds"):
            desktop.send_line("这句还没发", attempt, lambda: None)

        self.assertEqual(attempt["stage"], "typing")
        self.assertEqual(desktop.draft, "这句还没发")
        self.assertEqual(desktop.keys, [])

    def test_outbox_resumes_in_progress_job_and_persists_line_boundary(self):
        with tempfile.TemporaryDirectory() as directory:
            outbox = Path(directory)
            early = outbox / "reply-a.json"
            active = outbox / "reply-b.json"
            early.write_text(json.dumps({"text": "稍后消息"}), encoding="utf-8")
            active.write_text(json.dumps({"text": "正在发送\n第二行"}), encoding="utf-8")
            active.with_suffix(".state.json").write_text(json.dumps({
                "next": 0,
                "attempt": {"text": "正在发送", "stage": "typing", "draft": "正在", "target": "正在发送"},
            }), encoding="utf-8")
            desktop = Desktop(draft="正在")
            push_next(desktop, outbox)
            self.assertEqual(desktop.rows[-1], ("outgoing", "正在发送"))
            self.assertTrue(early.exists())
            self.assertEqual(json.loads(active.with_suffix(".state.json").read_text()), {"next": 1})
            push_next(desktop, outbox)
            self.assertEqual(desktop.rows[-1], ("outgoing", "第二行"))
            self.assertFalse(active.exists())


if __name__ == "__main__":
    unittest.main()
