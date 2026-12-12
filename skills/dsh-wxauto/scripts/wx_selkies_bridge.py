"""Bridge one pinned Linux WeChat conversation to an existing DSH session."""
import argparse
import base64
import difflib
import hashlib
import http.client
import http.cookiejar
import io
import json
import os
from pathlib import Path
import re
import ssl
import time
import unicodedata
import urllib.parse
import urllib.request
import uuid

from dsh_api import DshClient, DshError, extract_messages


class BridgeError(Exception):
    pass


class SnapshotChanged(BridgeError):
    pass


class DeliveryNeedsReview(BridgeError):
    pass


class DshRpcError(DshError):
    def __init__(self, message, code, details):
        super().__init__(message)
        self.code = code
        self.details = details


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def walk(node):
    yield node
    for child in node.get("children", []):
        yield from walk(child)


def matches(node, selector):
    return all(node.get(field) == value for field, value in selector.items())


def unique(node, selector, label):
    found = [item for item in walk(node) if matches(item, selector)]
    if len(found) != 1:
        raise BridgeError(f"{label}: expected one accessibility control, got {len(found)}")
    return found[0]


def new_rows(previous, current):
    if not previous or current == previous:
        return [] if previous else current
    for size in range(min(len(previous), len(current)), 0, -1):
        if all(same_visible_row(old, new) for old, new in zip(previous[-size:], current[:size])):
            return current[size:]
    raise BridgeError("Visible message history lost its overlap")


def normalize_draft(text):
    return unicodedata.normalize("NFC", text).replace("\u00a0", " ")


HTML_BREAK_LINE = re.compile(r"(?:<br\s*/?>\s*)+", re.IGNORECASE)


def delivery_key(direction, text):
    return hashlib.sha256(
        json.dumps([direction, normalize_draft(text)], ensure_ascii=False).encode()
    ).hexdigest()


def type_chunk(text, limit):
    # X11 temporarily binds unsupported keysyms. Small batches keep the
    # focused editor from missing part of a mapping change.
    symbols = set()
    for index, character in enumerate(text[:24]):
        symbols.add(character)
        if len(symbols) > limit:
            return text[:index]
    return text[:24]


MEDIA_NOTICES = {
    "动画表情": "[收到一个微信动画表情，画面内容未提供]",
    "表情": "[收到一个微信表情，画面内容未提供]",
    "自定义表情": "[收到一个微信自定义表情，画面内容未提供]",
    "图片": "[收到一张微信图片，画面内容未提供]",
}


class VisibleRows(list):
    def __init__(self):
        super().__init__()
        # Keep image bytes out of both viewport identity and its checkpoint.
        self.images = {}
        self.animations = {}


def media_region(image, left, right, y0, y1):

    # Leave both avatar gutters outside the image and stay within this row.
    x0, x1 = left + 64, right - 64
    if not (0 <= left < x0 < x1 < right <= image.width and 0 <= y0 < y1 <= image.height):
        return None
    return image.crop((x0, y0, x1, y1)), image.getpixel((right - 24, (y0 + y1) // 2))


def media_bounds(crop, background):
    from PIL import Image, ImageChops

    mask = ImageChops.difference(crop, Image.new("RGB", crop.size, background))
    mask = mask.convert("L").point(lambda value: 255 if value > 12 else 0)
    return mask.getbbox()


def encode_media(crop, fmt, **options):
    buffer = io.BytesIO()
    crop.save(buffer, format=fmt, **options)
    return {"data": base64.b64encode(buffer.getvalue()).decode("ascii"),
            "width": crop.width, "height": crop.height}


def capture_media_image(image, left, right, y0, y1):
    region = media_region(image, left, right, y0, y1)
    if not region:
        return None
    crop, background = region
    bounds = media_bounds(crop, background)
    if not bounds or bounds[2] - bounds[0] < 12 or bounds[3] - bounds[1] < 12:
        return None
    crop = crop.crop(bounds)
    crop.thumbnail((768, 768))
    return encode_media(crop, "JPEG", quality=88, optimize=True)


def encode_animation(samples, background):
    from PIL import Image, ImageChops

    bounds = [box for _, frame in samples if (box := media_bounds(frame, background))]
    if not bounds:
        return None
    union = (min(b[0] for b in bounds), min(b[1] for b in bounds),
             max(b[2] for b in bounds), max(b[3] for b in bounds))
    frames, times = [], []
    for timestamp, image in samples:
        frame = image.crop(union)
        frame.thumbnail((384, 384))
        if not frames or ImageChops.difference(frames[-1], frame).getbbox():
            frames.append(frame)
            times.append(timestamp)
    if len(frames) < 2:
        return None
    end = max(samples[-1][0] + 0.14, times[-1] + 0.14)
    durations = [max(20, round((b - a) * 1000)) for a, b in zip(times, times[1:] + [end])]
    animation = encode_media(frames[0], "GIF", save_all=True, append_images=frames[1:],
                             duration=durations, loop=0, optimize=True)
    animation["mediaType"] = "image/gif"

    # A vision backend may decode a GIF as a still. Include a compact ordered
    # storyboard so its attention does not depend on animated-GIF support.
    count = min(8, len(frames))
    selected = [frames[round(i * (len(frames) - 1) / (count - 1))] for i in range(count)]
    width, height = frames[0].size
    scale = min(1, 180 / max(width, height))
    tile = (max(1, round(width * scale)), max(1, round(height * scale)))
    columns = min(4, count)
    sheet = Image.new("RGB", (columns * (tile[0] + 8),
                             ((count + columns - 1) // columns) * (tile[1] + 8)), (255, 255, 255))
    for i, frame in enumerate(selected):
        sheet.paste(frame.resize(tile), ((i % columns) * (tile[0] + 8) + 4,
                                        (i // columns) * (tile[1] + 8) + 4))
    animation["storyboard"] = encode_media(sheet, "JPEG", quality=85, optimize=True)
    return animation


def same_visible_row(old, new):
    if old == new:
        return True
    # A media row can lose its visible avatar when partly scrolled out.
    # Keep the overlap if its label is unchanged and only one side is unknown.
    if not (isinstance(old, tuple) and isinstance(new, tuple)
            and "other" in (old[0], new[0])):
        return False
    old_text = MEDIA_NOTICES.get(old[1].strip("[]"), old[1]) if old[0] == "other" else old[1]
    return old_text == new[1] and new[1] in MEDIA_NOTICES.values()


def media_row(image, text, height, left, right, row_top, top, bottom):
    notice = MEDIA_NOTICES.get(text.strip("[]"))
    if not notice or height < 75:
        return None

    # Media tiles have no bubble, but the side gutters still show the avatar.
    y0, y1 = row_top + 12, row_top + 28
    if not top <= y0 < y1 <= bottom or right - left < 140:
        return "other", notice
    x_left, x_right = left + 25, right - 47
    left_colors = len(image.crop((x_left, y0, x_left + 20, y1)).getcolors(320))
    right_colors = len(image.crop((x_right, y0, x_right + 20, y1)).getcolors(320))
    if left_colors >= 12 and right_colors <= 2:
        return "incoming", notice
    if right_colors >= 12 and left_colors <= 2:
        return "outgoing", notice
    return "other", notice


class WeChat:
    def __init__(self, settings):
        self.settings = settings
        base = os.environ["DSH_WX_SELKIES_URL"].rstrip("/")
        url = urllib.parse.urlsplit(base)
        if url.scheme != "https" or not url.hostname or url.username or url.query or url.fragment:
            raise BridgeError("DSH_WX_SELKIES_URL must be an HTTPS desktop URL without credentials")
        credentials = f'{os.environ.get("DSH_WX_SELKIES_USER", "abc")}:{os.environ["DSH_WX_SELKIES_PASSWORD"]}'
        self.auth = "Basic " + base64.b64encode(credentials.encode()).decode("ascii")
        context = ssl.create_default_context(cafile=os.environ.get("DSH_WX_SELKIES_CA_FILE"))
        self.http = urllib.request.build_opener(NoRedirect(), urllib.request.HTTPSHandler(context=context))
        self.base = base + "/api/pelorus/"

    def request(self, path, data=None):
        body = None if data is None else json.dumps(data).encode()
        req = urllib.request.Request(self.base + path, data=body, headers={
            "Authorization": self.auth, "Content-Type": "application/json",
        })
        try:
            with self.http.open(req, timeout=15) as response:
                result = json.load(response)
        except (http.client.HTTPException, json.JSONDecodeError) as error:
            raise BridgeError("Selkies returned an incomplete or invalid response") from error
        if not isinstance(result, dict):
            raise BridgeError("Selkies returned an unexpected response")
        return result

    def tree(self):
        desktop = self.request("desktop")
        windows = [
            window for window in desktop["windows"]
            if matches(window, self.settings["window"]) and window["mapped"]
        ]
        hits = [window for window in windows if window["focused"] and not window["minimized"]]
        if not hits and self.settings.get("refocusWindow") and len(windows) == 1:
            window_id = windows[0]["id"]
            self.tool("look", window=window_id)
            hits = [window for window in self.request("desktop")["windows"]
                    if window["id"] == window_id and matches(window, self.settings["window"])
                    and window["focused"] and window["mapped"] and not window["minimized"]]
        if len(hits) != 1:
            raise BridgeError("Keep the configured WeChat window in the foreground")
        return self.request(f'window/{int(hits[0]["id"])}/tree')

    def screenshot(self, view):
        from PIL import Image

        result = self.request("tool", {"name": "screenshot", "arguments": {"window": view["id"]}})
        if result.get("failed") or not result.get("image"):
            raise BridgeError("Could not capture the WeChat window for message direction")
        image = Image.open(io.BytesIO(base64.b64decode(result["image"]))).convert("RGB")
        window = view["rect"]
        if image.size != (window["w"], window["h"]):
            raise BridgeError("WeChat screenshot geometry changed")
        return image

    def verify_media_view(self, view, message_list):
        check = self.tree()
        check_list = unique(check["tree"], self.settings["messages"], "message list")
        if check["id"] != view["id"] or check["rect"] != view["rect"] or check_list != message_list:
            raise SnapshotChanged("WeChat chat changed during the screenshot")

    def capture_animation(self, context):
        view, message_list, area, region = context
        first, background = region
        start = time.monotonic()
        samples = [(start, first)]
        while len(samples) < 90 and time.monotonic() - start < 18:
            time.sleep(max(0, samples[-1][0] + 0.20 - time.monotonic()))
            try:
                self.verify_media_view(view, message_list)
                frame = self.screenshot(view)
                self.verify_media_view(view, message_list)
            except (SnapshotChanged, OSError):
                break
            crop, _ = media_region(frame, *area)
            samples.append((time.monotonic(), crop))
        animation = encode_animation(samples, background)
        if animation and self.settings.get("nativeGif"):
            animation["native"] = True
        return animation

    def bubble_rows(self, view, message_list, capture_media=False):
        image = self.screenshot(view)
        self.verify_media_view(view, message_list)
        window = view["rect"]
        bounds = message_list.get("bounds")
        if not bounds:
            raise BridgeError("WeChat message list has no screen bounds")
        left = bounds["x"] - window["x"]
        right = left + bounds["w"]
        top = bounds["y"] - window["y"]
        bottom = top + bounds["h"]
        if not (0 <= left < right <= image.width and 0 <= top < bottom <= image.height):
            raise BridgeError("WeChat message list is outside the screenshot")
        result = VisibleRows()
        colors = self.settings["bubbleColors"]
        for row in message_list["children"]:
            if not matches(row, self.settings["row"]) or not row.get("states", {}).get("showing"):
                continue
            box = row.get("bounds")
            if not box:
                continue
            row_top = box["y"] - window["y"]
            y0 = max(top, row_top)
            y1 = min(bottom, row_top + box["h"])
            if y1 <= y0:
                continue
            text = row["name"].strip()
            media = media_row(image, text, box["h"], left, right, row_top, top, bottom)
            if media is not None:
                if capture_media and media[0] == "incoming":
                    area = (left, right, y0, y1)
                    attachment = capture_media_image(image, *area)
                    if attachment:
                        result.images[len(result)] = attachment
                        if (media[1] == MEDIA_NOTICES["动画表情"]
                                and y0 == row_top and y1 == row_top + box["h"]):
                            result.animations[len(result)] = (view, message_list, area,
                                                              media_region(image, *area))
                result.append(media)
                continue
            regions = {"incoming": (left + 72, left + 118), "outgoing": (right - 118, right - 74)}
            directions = []
            for direction, (x0, x1) in regions.items():
                region = image.crop((x0, y0, x1, y1))
                count = next((n for n, color in region.getcolors(region.width * region.height)
                              if color == tuple(colors[direction])), 0)
                if count >= 20:
                    directions.append(direction)
            if not directions and re.fullmatch(r"(?:\S+\s+)?\d{1,2}:\d{2}", text):
                continue
            # AT-SPI marks even partially clipped rows as showing. If their bubble
            # is gone, omit them. Other unsupported rows may serve as overlap anchors.
            if len(directions) != 1 or not text:
                if y0 == top or y1 == bottom:
                    continue
                result.append(("other", text))
                continue
            result.append((directions[0], text))
        return result

    def snapshot(self, capture_media=False):
        for attempt in range(3):
            try:
                return self.read_snapshot(capture_media)
            except SnapshotChanged:
                if attempt == 2:
                    raise
                time.sleep(0.25)

    def read_snapshot(self, capture_media=False):
        view = self.tree()
        root = view["tree"]
        title = unique(root, self.settings["title"], "chat title")
        if (title.get("text") or title.get("name")) != self.settings["chat"]:
            raise BridgeError("The configured private chat is not open")
        message_list = unique(root, self.settings["messages"], "message list")
        editor = unique(root, self.settings["editor"], "message editor")
        send = unique(root, self.settings["send"], "send button")
        if not editor.get("states", {}).get("editable"):
            raise BridgeError("The configured editor must expose its editable text")
        editor = {**editor, "text": editor.get("text") or ""}
        if self.settings.get("bubbleColors"):
            return view["rect"], editor, send, self.bubble_rows(view, message_list, capture_media)
        rows = []
        for row in message_list["children"]:
            if not matches(row, self.settings["row"]) or not row.get("states", {}).get("showing"):
                continue
            direction = [
                key for key in ("incoming", "outgoing")
                if any(matches(item, self.settings[key]) for item in walk(row))
            ]
            if len(direction) != 1:
                raise BridgeError("A visible message has no unambiguous sender marker")
            body = unique(row, self.settings["body"], "message body")
            text = body.get(self.settings.get("bodyField", "text"))
            if not isinstance(text, str) or not text.strip():
                raise BridgeError("A visible message has no readable text body")
            rows.append((direction[0], text))
        return view["rect"], editor, send, rows

    def tool(self, name, **arguments):
        result = self.request("tool", {"name": name, "arguments": arguments})
        if result.get("failed") is not False:
            raise BridgeError(f"WeChat desktop operation failed: {name}")

    def click(self, rect, control):
        bounds = control.get("bounds")
        states = control.get("states", {})
        if not bounds or not states.get("showing") or not states.get("enabled"):
            raise BridgeError("WeChat control is not visible or enabled")
        x = bounds["x"] + bounds["w"] // 2
        y = bounds["y"] + bounds["h"] // 2
        if not (rect["x"] <= x < rect["x"] + rect["w"] and rect["y"] <= y < rect["y"] + rect["h"]):
            raise BridgeError("WeChat control is outside its window")
        self.tool("click", at=[x, y])

    def send(self, text):
        # The Pelorus typing tool submits earlier lines when given literal newlines.
        for line in text.splitlines():
            if line.strip():
                self.send_line(line.strip())

    def focused_draft(self):
        view = self.tree()
        title = unique(view["tree"], self.settings["title"], "chat title")
        if (title.get("text") or title.get("name")) != self.settings["chat"]:
            raise BridgeError("The configured private chat is not open")
        editor = unique(view["tree"], self.settings["editor"], "message editor")
        if not editor.get("states", {}).get("editable"):
            raise BridgeError("The configured editor must expose its editable text")
        return view["rect"], editor, normalize_draft(editor.get("text") or "")

    def clear_owned_draft(self, observed):
        _, editor, draft = self.focused_draft()
        if not observed or draft != observed or not editor["states"].get("focused"):
            raise BridgeError("The bridge draft changed before recovery; leaving it untouched")
        self.tool("key", keys="ctrl+a")
        _, editor, draft = self.focused_draft()
        if draft != observed or not editor["states"].get("focused"):
            raise BridgeError("The bridge draft changed before recovery; leaving it untouched")
        self.tool("key", keys="BackSpace")
        if self.focused_draft()[2]:
            raise BridgeError("Could not clear the verified bridge draft")

    def prepare_draft(self, text, attempt, save, deadline):
        rect, editor, draft = self.focused_draft()
        if attempt.get("stage") != "typing":
            if draft:
                raise BridgeError("WeChat editor contains a draft")
            attempt.update(stage="typing", draft="", target="")
            save()
        if "discard" in attempt:
            if draft == attempt["discard"]:
                self.clear_owned_draft(draft)
                draft = ""
            if draft:
                raise BridgeError("WeChat editor contains a draft changed during recovery")
            attempt.update(draft="", target="")
            attempt.pop("discard")
            save()

        prefix, target = attempt["draft"], attempt["target"]
        if not (draft.startswith(prefix) and target.startswith(draft)):
            raise BridgeError("WeChat editor contains a draft outside the bridge's saved input")
        if not editor["states"].get("focused"):
            self.click(rect, editor)
        _, editor, current = self.focused_draft()
        if not editor["states"].get("focused") or current != draft:
            raise BridgeError("Could not verify focus on the unchanged WeChat draft")

        limit = attempt.get("limit", self.settings.get("typingDistinctLimit", 6))
        while draft != text:
            if time.monotonic() >= deadline:
                return False
            chunk = type_chunk(text[len(draft):], limit)
            target = draft + chunk
            attempt.update(draft=draft, target=target, limit=limit)
            save()
            self.tool("type", text=chunk)
            for _ in range(3):
                _, editor, current = self.focused_draft()
                if current == target or not editor["states"].get("focused"):
                    break
                time.sleep(0.15)
            if not editor["states"].get("focused"):
                raise BridgeError("WeChat editor lost focus during typing")
            if current != draft and current.startswith(draft) and target.startswith(current):
                draft = current
                continue

            if current != draft:
                typed = current[len(draft):]
                resembles_chunk = difflib.SequenceMatcher(None, chunk, typed).ratio() >= 0.5
                if not current.startswith(draft) or len(typed) > len(chunk) or not resembles_chunk:
                    raise BridgeError("WeChat draft could not be attributed to the bridge's typing")
                # Persist the exact observed value before touching the draft. A
                # failed recovery may only resume against that same value.
                attempt["discard"] = current
                save()
                self.clear_owned_draft(current)
                attempt.pop("discard")
                draft = ""

            if limit == 1:
                if draft:
                    attempt["discard"] = draft
                    save()
                    self.clear_owned_draft(draft)
                raise DeliveryNeedsReview("WeChat could not type this line reliably")
            limit = max(1, limit // 2)
            attempt.update(draft=draft, target=draft, limit=limit)
            save()
        return True

    def wait_for_delivery(self, text, before):
        expected = delivery_key("outgoing", text)
        for _ in range(8):
            rect, editor, button, rows = self.snapshot()
            after = [delivery_key(direction, body) for direction, body in rows]
            try:
                additions = new_rows(before, after)
            except BridgeError:
                additions = []
            draft = normalize_draft(editor["text"])
            if not draft and expected in additions:
                return True, False
            time.sleep(0.3)
        return False, draft == text and after == before

    def send_line(self, text, attempt=None, save=None):
        text = normalize_draft(text)
        deadline = time.monotonic() + 15 if save is not None else float("inf")
        if save is None:
            save = lambda: None
        if attempt is None:
            attempt = {}
        if "text" in attempt and attempt["text"] != text:
            raise DeliveryNeedsReview("WeChat outbox text changed during an active send")
        if HTML_BREAK_LINE.fullmatch(text):
            if attempt.get("stage"):
                raise DeliveryNeedsReview("HTML line break already had a WeChat send attempt")
            return True
        attempt["text"] = text
        if attempt.get("stage") == "clicking":
            delivered, unchanged = self.wait_for_delivery(text, attempt["before"])
            if delivered:
                return True
            if not unchanged:
                raise DeliveryNeedsReview("WeChat send outcome is uncertain")
            if attempt.get("retried"):
                self.clear_owned_draft(text)
                raise DeliveryNeedsReview("WeChat did not accept two send attempts")
            attempt["retried"] = True
        else:
            if not self.prepare_draft(text, attempt, save, deadline):
                return False

        rect, editor, button, rows = self.snapshot()
        if normalize_draft(editor["text"]) != text:
            raise BridgeError("WeChat draft changed before delivery")
        send_key = None
        if not button.get("bounds"):
            send_key = self.settings.get("sendKey")
            if send_key not in ("Return", "ctrl+Return"):
                raise BridgeError("WeChat send button has no screen bounds or configured send key")
            states = button.get("states", {})
            if not (states.get("showing") and states.get("enabled") and editor["states"].get("focused")):
                raise BridgeError("WeChat send button and focused editor are not ready")
        before = [delivery_key(direction, body) for direction, body in rows]
        if attempt.get("stage") == "clicking" and before != attempt["before"]:
            raise DeliveryNeedsReview("WeChat visible messages changed during send recovery")
        attempt.update(stage="clicking", before=before)
        save()
        if send_key is None:
            self.click(rect, button)
        else:
            self.tool("key", keys=send_key)
        delivered, _ = self.wait_for_delivery(text, before)
        if not delivered:
            raise BridgeError("WeChat send outcome is awaiting verification")
        return True


class TypertDshClient(DshClient):
    """Current DSH HTTP RPC over the existing authenticated browser session."""
    def __init__(self, base, cookie_file):
        super().__init__(base=base)
        self.cookie_file = cookie_file

    def authenticated_opener(self):
        cookies = http.cookiejar.MozillaCookieJar(self.cookie_file)
        cookies.load()
        return urllib.request.build_opener(NoRedirect(), urllib.request.HTTPCookieProcessor(cookies))

    def rpc(self, method, payload=None, timeout=None):
        endpoint = method.replace(".", "/")
        argument = "_request" if endpoint == "session/list" else "request"
        content = json.dumps({
            "type": "client-request",
            "rpcId": str(uuid.uuid4()),
            "method": endpoint,
            "payload": {"args": {argument: payload or {}}},
        }).encode()
        req = urllib.request.Request(
            f"{self.base}/api/{endpoint}", data=content,
            headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            with self.authenticated_opener().open(req, timeout=timeout or self.timeout) as response:
                result = json.load(response)["result"]
        except urllib.error.URLError as error:
            raise DshError(f"DSH {endpoint} failed: {error}") from error
        except (http.client.HTTPException, KeyError, json.JSONDecodeError) as error:
            raise DshError(f"DSH {endpoint} returned an incomplete or invalid response") from error
        if not result["ok"]:
            error = result["error"]
            code = error.get("code")
            raise DshRpcError(f"DSH {endpoint} failed: {code}: {error.get('message')}",
                              code, error.get("details") or {})
        return result.get("value")

    def history(self, session_id, max_messages=40):
        projection = self.rpc("session/projections", {"sessionId": session_id})
        if not projection or projection.get("kind") != "sequenced":
            raise DshError("DSH did not return a current session cursor")
        page = self.rpc("session/page", {
            "address": {"kind": "session", "sessionId": session_id},
            "throughSeq": projection["asOfSeq"],
            "maxMessages": min(max_messages, 40),
        })
        return {"events": [item for item in page["records"] if item.get("type") == "event"]}

    def upload_animation(self, session_id, data):
        query = urllib.parse.urlencode({"sessionId": session_id, "name": "wechat-sticker.gif"})
        req = urllib.request.Request(
            f"{self.base}/api/session/uploadFileBinary?{query}",
            data=base64.b64decode(data, validate=True),
            headers={"Content-Type": "application/octet-stream"}, method="POST",
        )
        try:
            with self.authenticated_opener().open(req, timeout=self.timeout) as response:
                result = json.load(response)
        except urllib.error.HTTPError as error:
            if error.code in {403, 404, 405}:
                return None
            raise DshError(f"DSH GIF upload failed: HTTP {error.code}") from error
        if not result.get("ok"):
            return None
        receipt = (result.get("value") or {}).get("receiptId")
        if not isinstance(receipt, str) or not receipt:
            raise DshError("DSH GIF upload returned no file receipt")
        return receipt

    def prompt(self, session_id, text, mode="queue", request_id=None, image=None):
        content = [{"type": "text", "text": text}]
        if image is not None:
            if image.get("storyboard"):
                if image.get("native"):
                    content.append({"type": "image", "mediaType": "image/gif",
                                    "data": image["data"], "name": "wechat-sticker.gif"})
                content.append({"type": "image", "mediaType": "image/jpeg",
                                "data": image["storyboard"]["data"], "name": "wechat-storyboard.jpg"})
                if not image.get("native"):
                    content.append({"type": "file", "receiptId": image["receiptId"]})
            else:
                filename = "wechat-storyboard.jpg" if image.get("orderedFrames") else "wechat-message.jpg"
                content.append({"type": "image", "mediaType": "image/jpeg",
                                "data": image["data"], "name": filename})
        return self.rpc("session/prompt", {
            "requestId": request_id or str(uuid.uuid4()),
            "sessionId": session_id,
            "mode": mode,
            "content": content,
        })


def events(client, session):
    history = client.history(session, max_messages=400)
    return sorted(history.get("events", []), key=lambda entry: entry["event"]["seq"])


INTERNAL_CONTEXT = re.compile(
    r"</?(?:user_message|assistant_message|runtime-memory-file)\b"
    r"|MNEMON RUNTIME MEMORY SNAPSHOT"
    r"|^\s*Time sampled while preparing turn \d+, step \d+:"
    r"|^\s*Elapsed since the preceding model-visible message:",
    re.IGNORECASE | re.MULTILINE,
)


def reply_for(entries, prompt, since):
    """Accept only the completed turn containing this bridge's unique prompt."""
    turn = None
    seen = False
    reply = []
    for entry in entries:
        event = entry["event"]
        if event["seq"] <= since:
            continue
        kind = event["type"]
        data = event.get("data") or {}
        if kind == "turn/start":
            if seen:
                raise BridgeError("Another DSH turn started before the WeChat turn ended")
            turn = data.get("turn")
        elif kind == "user/message":
            source = (data.get("source") or {}).get("kind")
            if source in {"time-context", "dsh-mnemon", "tool-jobs"}:
                continue
            if seen:
                raise BridgeError("Another user message interrupted the WeChat turn")
            messages = extract_messages([entry])
            seen = bool(messages and messages[0]["text"] == prompt)
        elif seen and kind == "assistant/message" and data.get("turn") == turn:
            reply.extend(message["text"] for message in extract_messages([entry])
                         if message["role"] == "assistant")
        elif seen and kind == "turn/end" and data.get("turn") == turn:
            if (data.get("reason") or {}).get("kind") != "completed":
                raise BridgeError("DSH did not complete the WeChat turn")
            if any(INTERNAL_CONTEXT.search(text) for text in reply):
                raise BridgeError("DSH assistant output contained internal context")
            return True, reply[-1].strip() if reply else ""
    return False, ""


def save_outbox_state(path, value):
    temporary = path.with_suffix(".progress-tmp")
    temporary.write_text(json.dumps(value), encoding="utf-8")
    temporary.replace(path)


def push_next(wx, directory):
    candidates = sorted(item for item in directory.glob("*.json")
                        if not item.name.endswith(".state.json"))
    # Resume a half-finished send before an earlier-named job can mistake its
    # draft for unrelated input. Prefer direct replies among untouched jobs.
    candidates.sort(key=lambda item: (not item.with_suffix(".state.json").is_file(),
                                      not item.name.startswith("reply-")))
    for item in candidates:
        state_path = item.with_suffix(".state.json")
        try:
            payload = json.loads(item.read_text(encoding="utf-8"))
            text = payload["text"]
            if INTERNAL_CONTEXT.search(text):
                raise DeliveryNeedsReview("Queued WeChat message contained internal context")
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            state = (json.loads(state_path.read_text(encoding="utf-8"))
                     if state_path.exists() else {"next": 0})
            index = state["next"]
            if state.get("sending"):
                # Old checkpoints could not distinguish typing from delivery.
                raise DeliveryNeedsReview("Legacy send outcome is uncertain")
            if not 0 <= index <= len(lines):
                raise ValueError("invalid delivery progress")
            if index < len(lines):
                attempt = state.setdefault("attempt", {})
                if not wx.send_line(lines[index], attempt, lambda: save_outbox_state(state_path, state)):
                    return
                index += 1
                save_outbox_state(state_path, {"next": index})
                if index < len(lines):
                    return
            item.unlink()
            state_path.unlink(missing_ok=True)
            print(f"WeChat outbox message delivered: {item.name}", flush=True)
        except (DeliveryNeedsReview, KeyError, TypeError, ValueError) as error:
            item.rename(item.with_suffix(".needs-review"))
            print(f"WeChat outbox message needs review: {item.name} ({error})", flush=True)
        return


def receive_one(client, session, entry, state, checkpoint, outbox, timeout):
    text = entry["text"]
    image = entry.get("image") if isinstance(client, TypertDshClient) else None
    mode = entry.get("imageAccepted")
    if image is not None:
        mode = "animation" if image.get("storyboard") else "storyboard" if image.get("orderedFrames") else "image"
        if mode == "animation" and image.get("native"):
            mode = "native-animation"
    if mode:
        caption = {
            "animation": "，附件包括从微信录制的 GIF 文件和分镜；分镜按从左到右、从上到下的顺序排列]",
            "native-animation": "，附件包括从微信录制的 GIF 和分镜；分镜按从左到右、从上到下的顺序排列]",
            "storyboard": "，附件是动图分镜；按从左到右、从上到下的顺序排列]",
        }.get(mode, "，附件是该消息在微信里的可见画面]")
        text = text.replace("，画面内容未提供]", caption)
    prompt = f'<wechat_private_message id="{entry["id"]}">\n{text}\n</wechat_private_message>'
    if not entry.get("started"):
        session_info = client.get_session(session)
        if not session_info or session_info.get("running"):
            return
        history = events(client, session)
        entry["since"] = history[-1]["event"]["seq"] if history else -1
        entry["started"] = time.time()
        if isinstance(client, TypertDshClient):
            entry["requestId"] = "wxauto-selkies-" + entry["id"]
        save_outbox_state(checkpoint, state)
        if "requestId" not in entry:
            client.prompt(session, prompt)
            print("WeChat incoming message submitted to DSH.", flush=True)
            return
    if entry.get("requestId") and not entry.get("submitted") and time.time() - entry["started"] < timeout:
        # Typert deduplicates requestId against the session log and the pending inbox.
        request = {"request_id": entry["requestId"]}
        if image is not None:
            if image.get("storyboard") and not image.get("native") and not image.get("receiptId"):
                receipt = client.upload_animation(session, image["data"])
                if not receipt:
                    entry["image"] = {**image["storyboard"], "orderedFrames": True}
                    save_outbox_state(checkpoint, state)
                    print("DSH file upload unavailable; using the sticker storyboard.", flush=True)
                    return
                image["receiptId"] = receipt
                save_outbox_state(checkpoint, state)
            request["image"] = image
        try:
            client.prompt(session, prompt, **request)
        except DshRpcError as error:
            if image is None or error.code != "session/attachment-invalid":
                raise
            if image.get("storyboard"):
                if (not image.get("native") and error.details.get("reason") == "FILE_NOT_STAGED"
                        and not image.get("restaged")):
                    image.pop("receiptId", None)
                    image["restaged"] = True
                else:
                    entry["image"] = {**image["storyboard"], "orderedFrames": True}
            else:
                entry.pop("image")
            save_outbox_state(checkpoint, state)
            print("DSH rejected the WeChat image attachment; using the available fallback.", flush=True)
            return
        entry["submitted"] = True
        if image is not None:
            entry["imageAccepted"] = mode
            entry.pop("image")
        save_outbox_state(checkpoint, state)
        print("WeChat incoming message submitted to DSH.", flush=True)
        return
    try:
        complete, reply = reply_for(events(client, session), prompt, entry["since"])
    except BridgeError as error:
        print(f"WeChat turn ended without a reply: {error}", flush=True)
        complete, reply = True, ""
    if not complete:
        if time.time() - entry["started"] < timeout:
            return
        print("WeChat turn timed out; its inbox record needs review.", flush=True)
        save_outbox_state(outbox / f'inbox-{entry["id"]}.needs-review', entry)
    elif reply and not reply.startswith("[[NO_REPLY"):
        target = outbox / f'reply-{entry["id"]}.json'
        if not target.exists():
            save_outbox_state(target, {"text": reply})
    state["pending"].pop(0)
    save_outbox_state(checkpoint, state)


def state_directory(settings):
    key = hashlib.sha256(json.dumps([settings["sessionId"], settings["chat"]]).encode()).hexdigest()[:16]
    home = Path(os.environ.get("DSH_HOME", Path.home() / ".dsh"))
    override = os.environ.get("DSH_WX_OUTBOX")
    return Path(override) if override else home / "wxauto-selkies" / key


def check_health(settings):
    status = json.loads((state_directory(settings) / "health.state.json").read_text(encoding="utf-8"))
    age = time.time() - status["updatedAt"]
    if age > max(90, 3 * settings.get("pollSeconds", 3)) or age < -30:
        raise BridgeError("WeChat bridge heartbeat is stale")
    if status["faults"]:
        raise BridgeError("WeChat bridge degraded: " + ", ".join(status["faults"]))
    print("WeChat bridge heartbeat and queues healthy.")


def run(settings, check=False, inspect=False):
    wx = WeChat(settings)
    if inspect:
        print(json.dumps(wx.tree(), ensure_ascii=False, indent=2))
        return
    session = settings["sessionId"]
    if not isinstance(session, str) or not session.strip():
        raise BridgeError("Set sessionId to the existing DSH conversation ID")
    cookie_file = os.environ.get("DSH_WEB_COOKIE_FILE")
    client = (TypertDshClient(settings.get("dshBase"), cookie_file) if cookie_file
              else DshClient(base=settings.get("dshBase")))
    if check:
        if client.get_session(session) is None:
            raise BridgeError("The configured DSH session is unavailable")
        _, _, _, previous = wx.snapshot()
        if {direction for direction, _ in previous} != {"incoming", "outgoing"}:
            raise BridgeError("Show one incoming and one outgoing text message to verify direction selectors")
        print(f"WeChat chat and DSH session found. Visible text rows: {len(previous)}.")
        return
    outbox = state_directory(settings)
    outbox.mkdir(mode=0o700, parents=True, exist_ok=True)
    poll_interval = settings.get("pollSeconds", 3)
    task_timeout = settings.get("taskTimeout", 900)
    if not (1 <= poll_interval <= 60 and 10 <= task_timeout <= 3600):
        raise BridgeError("Set pollSeconds to 1–60 and taskTimeout to 10–3600")
    typing_limit = settings.get("typingDistinctLimit", 6)
    if type(typing_limit) is not int or not 1 <= typing_limit <= 24:
        raise BridgeError("Set typingDistinctLimit to an integer from 1 to 24")
    checkpoint = outbox / "inbox.state.json"
    state = json.loads(checkpoint.read_text(encoding="utf-8")) if checkpoint.exists() else None
    health_path = outbox / "health.state.json"
    heartbeat = 0
    last_dsh_check = 0
    dsh_health = None
    previous_faults = {}
    print("Linux WeChat bridge started; checking the inbox and outbox.", flush=True)
    while True:
        faults = {}
        try:
            _, _, _, current = wx.snapshot(capture_media=isinstance(client, TypertDshClient))
            if state is None:
                initial = {"rows": current, "pending": []}
                save_outbox_state(checkpoint, initial)
                state = initial
            else:
                state = advance_inbox(state, current, checkpoint, wx.capture_animation)
        except (BridgeError, OSError) as error:
            faults["wechat-read"] = str(error)
        try:
            if state and state["pending"]:
                receive_one(client, session, state["pending"][0], state, checkpoint, outbox, task_timeout)
            if time.monotonic() - last_dsh_check >= 30 or not last_dsh_check:
                last_dsh_check = time.monotonic()
                dsh_health = None if client.get_session(session) else "Configured DSH session unavailable"
        except (BridgeError, DshError, OSError) as error:
            dsh_health = str(error)
        if dsh_health:
            faults["dsh"] = dsh_health
        try:
            push_next(wx, outbox)
        except (BridgeError, OSError) as error:
            faults["wechat-send"] = str(error)
        if faults != previous_faults:
            for phase, error in faults.items():
                if previous_faults.get(phase) != error:
                    print(f"WeChat bridge will retry ({phase}): {error}", flush=True)
            for phase in previous_faults.keys() - faults.keys():
                print(f"WeChat bridge recovered ({phase}).", flush=True)
        if faults != previous_faults or not heartbeat or time.monotonic() - heartbeat >= 25:
            save_outbox_state(health_path, {"updatedAt": time.time(), "faults": sorted(faults)})
            heartbeat = time.monotonic()
        previous_faults = faults
        time.sleep(poll_interval)


def advance_inbox(state, current, checkpoint, capture_animation=None):
    previous = [tuple(row) for row in state["rows"]]
    if current == previous or not current:
        return state
    try:
        additions = new_rows(previous, current)
    except BridgeError:
        if [tuple(row) for row in state.get("gap", [])] != current:
            state["gap"] = current
            save_outbox_state(checkpoint, state)
            raise
        print("WeChat viewport gap: using the last stable snapshot as a new baseline.", flush=True)
        additions = []
    pending = list(state["pending"])
    images = getattr(current, "images", {})
    animations = getattr(current, "animations", {})
    for index, (direction, text) in enumerate(additions, len(current) - len(additions)):
        if direction == "incoming":
            entry = {"id": uuid.uuid4().hex, "text": text}
            if index in images:
                entry["image"] = images[index]
                if capture_animation and index in animations:
                    try:
                        clip = capture_animation(animations[index])
                    except (BridgeError, OSError):
                        clip = None
                    if clip:
                        entry["image"] = clip
            pending.append(entry)
    updated = {"rows": list(current), "pending": pending}
    save_outbox_state(checkpoint, updated)
    return updated


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=os.environ.get("DSH_WX_SELKIES_CONFIG"))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--inspect", action="store_true")
    mode.add_argument("--health", action="store_true")
    args = parser.parse_args()
    if not args.config:
        parser.error("set DSH_WX_SELKIES_CONFIG or pass --config")
    try:
        with open(args.config, encoding="utf-8-sig") as file:
            settings = json.load(file)
        if args.health:
            check_health(settings)
            return
        fields = ("window",) if args.inspect else (
            "window", "title", "messages", "editor", "send", "row",
        )
        if not args.inspect and not settings.get("bubbleColors"):
            fields += ("incoming", "outgoing", "body")
        for field in fields:
            value = settings.get(field)
            if not isinstance(value, dict) or not value:
                raise BridgeError(f"Set a nonempty selector for {field}")
        run(settings, args.check, args.inspect)
    except KeyboardInterrupt:
        return
    except (BridgeError, DshError, KeyError, OSError, TypeError, ValueError) as error:
        parser.exit(1, f"Linux WeChat bridge stopped: {error}\n")


if __name__ == "__main__":
    main()
