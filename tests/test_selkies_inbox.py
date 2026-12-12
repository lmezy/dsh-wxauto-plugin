import base64
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "dsh-wxauto" / "scripts"))
from wx_selkies_bridge import (BridgeError, TypertDshClient, advance_inbox,
                               capture_media_image, check_health, encode_animation, media_row, MEDIA_NOTICES, new_rows, VisibleRows,
                               receive_one, reply_for, save_outbox_state)


class DshWithLostAcknowledgment(TypertDshClient):
    def __init__(self):
        self.requests = []
        self.entries = []

    def get_session(self, session):
        return {"running": False}

    def history(self, session, **kwargs):
        return {"events": self.entries}

    def prompt(self, session, prompt, request_id=None):
        self.requests.append(request_id)
        if len(self.requests) > 1:
            return

        def event(seq, kind, **data):
            return {"event": {"seq": seq, "type": kind, "data": data}}

        def content(text):
            return [{"type": "text", "text": text}]

        self.entries = [
            event(0, "turn/start", turn=1),
            event(1, "user/message", content=content(prompt)),
            event(2, "assistant/message", turn=1, message={"content": content("回复")}),
            event(3, "turn/end", turn=1, reason={"kind": "completed"}),
        ]
        raise OSError("acknowledgment lost")


class InboxRecoveryTests(unittest.TestCase):
    def test_rejects_turn_with_internal_context_in_an_earlier_assistant_message(self):
        def event(seq, kind, **data):
            return {"event": {"seq": seq, "type": kind, "data": data}}

        def message(text):
            return {"content": [{"type": "text", "text": text}]}

        entries = [
            event(1, "turn/start", turn=1),
            event(2, "user/message", **message("练完了")),
            event(3, "assistant/message", turn=1, message=message(
                "练完就歇会儿。\n\nTime sampled while preparing turn 802, step 1: 2026-12-12T19:27:42+08:00"
            )),
            event(4, "assistant/message", turn=1, message=message("记得补点水。")),
            event(5, "turn/end", turn=1, reason={"kind": "completed"}),
        ]
        with self.assertRaisesRegex(BridgeError, "contained internal context"):
            reply_for(entries, "练完了", 0)

    def test_lost_dsh_acknowledgment_reuses_persisted_request_id(self):
        with tempfile.TemporaryDirectory() as directory:
            outbox = Path(directory)
            checkpoint = outbox / "inbox.state.json"
            before = [("incoming", "old"), ("outgoing", "anchor")]
            state = advance_inbox({"rows": before, "pending": []},
                                  [before[-1], ("incoming", "new")], checkpoint)
            self.assertEqual(len(state["pending"]), 1)
            client = DshWithLostAcknowledgment()
            with self.assertRaises(OSError):
                receive_one(client, "session", state["pending"][0], state, checkpoint, outbox, 900)
            state = json.loads(checkpoint.read_text())
            receive_one(client, "session", state["pending"][0], state, checkpoint, outbox, 900)
            receive_one(client, "session", state["pending"][0], state, checkpoint, outbox, 900)
            self.assertEqual(len(client.requests), 2)
            self.assertEqual(client.requests[0], client.requests[1])
            self.assertTrue(client.requests[0])
            self.assertEqual(state["pending"], [])
            replies = list(outbox.glob("reply-*.json"))
            self.assertEqual(len(replies), 1)
            self.assertEqual(json.loads(replies[0].read_text()), {"text": "回复"})

    def test_media_overlap_preserves_following_text_when_avatar_is_clipped(self):
        notice = MEDIA_NOTICES["动画表情"]
        self.assertEqual(
            new_rows([("outgoing", "old"), ("incoming", notice)],
                     [("other", notice), ("incoming", "new text")]),
            [("incoming", "new text")],
        )
        self.assertEqual(
            new_rows([("other", "动画表情")],
                     [("incoming", notice), ("incoming", "new text")]),
            [("incoming", "new text")],
        )
        with self.assertRaises(BridgeError):
            new_rows([("incoming", notice)], [("outgoing", notice)])

    def test_sticker_direction_uses_avatar_and_keeps_ordinary_text(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow is required for bubble-colour mode")
        background = (30, 30, 31)
        left, right, row_top, top, bottom = 5, 345, 15, 0, 167
        notice = MEDIA_NOTICES["动画表情"]
        image = Image.new("RGB", (350, 167), background)
        self.assertEqual(media_row(image, "动画表情", 152, left, right, row_top, top, bottom),
                         ("other", notice))
        for x in range(left + 25, left + 45):
            for y in range(row_top + 12, row_top + 28):
                image.putpixel((x, y), (x, y, 120))
        self.assertEqual(media_row(image, "动画表情", 152, left, right, row_top, top, bottom),
                         ("incoming", notice))
        self.assertEqual(media_row(image.transpose(Image.Transpose.FLIP_LEFT_RIGHT),
                                   "[动画表情]", 152, left, right, row_top, top, bottom),
                         ("outgoing", notice))
        self.assertIsNone(media_row(image, "动画表情", 57, left, right, row_top, top, bottom))

    def test_media_attachment_is_cropped_and_persisted_only_for_new_incoming_row(self):
        try:
            from PIL import Image, ImageDraw
        except ImportError:
            self.skipTest("Pillow is required for bubble-colour mode")
        screenshot = Image.new("RGB", (300, 190), (30, 30, 31))
        canvas = ImageDraw.Draw(screenshot)
        canvas.rectangle((25, 36, 44, 55), fill=(0, 255, 0))  # avatar
        canvas.rectangle((75, 115, 124, 164), fill=(0, 0, 255))  # next row
        canvas.rectangle((75, 40, 124, 89), fill=(255, 0, 0))  # media
        image = capture_media_image(screenshot, 0, 300, 25, 105)
        self.assertEqual((image["width"], image["height"]), (50, 50))
        decoded = Image.open(io.BytesIO(base64.b64decode(image["data"])))
        red, green, blue = decoded.getpixel((25, 25))
        self.assertGreater(red, 240)
        self.assertLess(max(green, blue), 15)

        notice = MEDIA_NOTICES["图片"]
        rows = VisibleRows()
        rows.extend([("outgoing", "anchor"), ("incoming", notice), ("outgoing", notice)])
        rows.images.update({1: image, 2: image})
        with tempfile.TemporaryDirectory() as directory:
            checkpoint = Path(directory) / "inbox.state.json"
            state = advance_inbox({"rows": [("outgoing", "anchor")], "pending": []}, rows, checkpoint)
            self.assertEqual(len(state["pending"]), 1)
            self.assertEqual(state["pending"][0]["image"], image)
            self.assertEqual(json.loads(checkpoint.read_text())["rows"][1], ["incoming", notice])
            rows.images[1] = {"data": "changed frame"}
            self.assertIs(advance_inbox(state, rows, checkpoint), state)

    def test_animation_retains_moving_frames_and_adds_ordered_storyboard(self):
        try:
            from PIL import Image, ImageDraw
        except ImportError:
            self.skipTest("Pillow is required for animation capture")
        background = (30, 30, 31)
        samples = []
        for i, color in enumerate(((250, 30, 20), (20, 180, 250), (255, 190, 20))):
            frame = Image.new("RGB", (180, 100), background)
            ImageDraw.Draw(frame).rectangle((i * 20 + 10, 30, i * 20 + 59, 79), fill=color)
            samples.append((1 + i * 0.2, frame))
        attachment = encode_animation(samples, background)
        self.assertEqual(attachment["mediaType"], "image/gif")
        original = Image.open(io.BytesIO(base64.b64decode(attachment["data"])))
        self.assertEqual(original.n_frames, 3)
        self.assertEqual(original.size, (90, 50))
        original.seek(1)
        self.assertEqual(original.convert("RGB").getpixel((40, 25)), (20, 180, 250))
        sheet = Image.open(io.BytesIO(base64.b64decode(attachment["storyboard"]["data"])))
        self.assertGreater(sheet.width, 3 * original.width)
        self.assertIsNone(encode_animation([samples[0], samples[0]], background))

        client = TypertDshClient("http://127.0.0.1:3080", "unused")
        with patch.object(client, "rpc") as call:
            client.prompt("existing-session", "marker", image={**attachment, "receiptId": "staged-gif"})
        content = call.call_args.args[1]["content"]
        self.assertEqual(content[1]["mediaType"], "image/jpeg")
        self.assertEqual(content[2], {"type": "file", "receiptId": "staged-gif"})
        with patch.object(client, "rpc") as native_call:
            client.prompt("existing-session", "marker", image={**attachment, "native": True})
        self.assertEqual([p.get("mediaType") for p in native_call.call_args.args[1]["content"]],
                         [None, "image/gif", "image/jpeg"])

    def test_new_animation_automatically_captures_once(self):
        rows = VisibleRows()
        rows.extend([("incoming", "anchor"), ("incoming", MEDIA_NOTICES["动画表情"])])
        rows.images[1] = {"data": "single"}
        rows.animations[1] = "verified-animation"
        clip = {"data": "gif", "native": True, "storyboard": {"data": "ordered-frames"}}
        calls = []

        def capture(context):
            calls.append(context)
            return clip

        with tempfile.TemporaryDirectory() as directory:
            checkpoint = Path(directory) / "inbox.state.json"
            before = {"rows": [rows[0]], "pending": []}
            state = advance_inbox(before, rows, checkpoint, capture)
            self.assertEqual(state["pending"][0]["image"], clip)
            self.assertIs(advance_inbox(state, rows, checkpoint, capture), state)
            self.assertEqual(calls, ["verified-animation"])

    def test_typert_prompt_contains_an_image_part(self):
        client = TypertDshClient("http://127.0.0.1:3080", "unused")
        with patch.object(client, "rpc") as call:
            client.prompt("existing-session", "marker", request_id="stable", image={"data": "abc"})
        method, payload = call.call_args.args
        self.assertEqual(method, "session/prompt")
        self.assertEqual(payload["requestId"], "stable")
        self.assertEqual(payload["content"], [
            {"type": "text", "text": "marker"},
            {"type": "image", "mediaType": "image/jpeg", "data": "abc", "name": "wechat-message.jpg"},
        ])

    def test_health_distinguishes_ready_degraded_and_stale(self):
        with tempfile.TemporaryDirectory() as directory:
            status = Path(directory) / "health.state.json"
            settings = {"chat": "private", "sessionId": "session"}
            with patch.dict(os.environ, {"DSH_WX_OUTBOX": directory}):
                save_outbox_state(status, {"updatedAt": time.time(), "faults": []})
                check_health(settings)
                save_outbox_state(status, {"updatedAt": time.time(), "faults": ["wechat-send"]})
                with self.assertRaisesRegex(BridgeError, "wechat-send"):
                    check_health(settings)
                save_outbox_state(status, {"updatedAt": 0, "faults": []})
                with self.assertRaisesRegex(BridgeError, "stale"):
                    check_health(settings)


if __name__ == "__main__":
    unittest.main()
