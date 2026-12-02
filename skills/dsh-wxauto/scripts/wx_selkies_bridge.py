"""Bridge one pinned Linux WeChat conversation to an existing DSH session."""
import argparse
import base64
import hashlib
import http.cookiejar
import io
import json
import os
from pathlib import Path
import re
import ssl
import time
import urllib.parse
import urllib.request
import uuid

from dsh_api import DshClient, DshError, extract_messages


class BridgeError(Exception):
    pass


class SnapshotChanged(BridgeError):
    pass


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
        if previous[-size:] == current[:size]:
            return current[size:]
    raise BridgeError("Visible message history lost its overlap")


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
        with self.http.open(req, timeout=15) as response:
            return json.load(response)

    def tree(self):
        desktop = self.request("desktop")
        hits = [
            window for window in desktop["windows"]
            if matches(window, self.settings["window"]) and window["focused"]
            and window["mapped"] and not window["minimized"]
        ]
        if len(hits) != 1:
            raise BridgeError("Keep the configured WeChat window in the foreground")
        return self.request(f'window/{int(hits[0]["id"])}/tree')

    def bubble_rows(self, view, message_list):
        from PIL import Image

        result = self.request("tool", {"name": "screenshot", "arguments": {"window": view["id"]}})
        if result.get("failed") or not result.get("image"):
            raise BridgeError("Could not capture the WeChat window for message direction")
        image = Image.open(io.BytesIO(base64.b64decode(result["image"]))).convert("RGB")
        window = view["rect"]
        if image.size != (window["w"], window["h"]):
            raise BridgeError("WeChat screenshot geometry changed")
        check = self.tree()
        check_list = unique(check["tree"], self.settings["messages"], "message list")
        if check["id"] != view["id"] or check["rect"] != window or check_list != message_list:
            raise SnapshotChanged("WeChat chat changed during the screenshot")

        bounds = message_list["bounds"]
        left = bounds["x"] - window["x"]
        right = left + bounds["w"]
        top = bounds["y"] - window["y"]
        bottom = top + bounds["h"]
        if not (0 <= left < right <= image.width and 0 <= top < bottom <= image.height):
            raise BridgeError("WeChat message list is outside the screenshot")
        result = []
        colors = self.settings["bubbleColors"]
        for row in message_list["children"]:
            if not matches(row, self.settings["row"]) or not row.get("states", {}).get("showing"):
                continue
            box = row["bounds"]
            y0 = max(top, box["y"] - window["y"])
            y1 = min(bottom, box["y"] + box["h"] - window["y"])
            if y1 <= y0:
                continue
            regions = {"incoming": (left + 72, left + 118), "outgoing": (right - 118, right - 74)}
            directions = []
            for direction, (x0, x1) in regions.items():
                region = image.crop((x0, y0, x1, y1))
                count = next((n for n, color in region.getcolors(region.width * region.height)
                              if color == tuple(colors[direction])), 0)
                if count >= 20:
                    directions.append(direction)
            text = row["name"].strip()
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

    def snapshot(self):
        for attempt in range(3):
            try:
                return self.read_snapshot()
            except SnapshotChanged:
                if attempt == 2:
                    raise
                time.sleep(0.25)

    def read_snapshot(self):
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
            return view["rect"], editor, send, self.bubble_rows(view, message_list)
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

    def send_line(self, text):
        rect, editor, _, before = self.snapshot()
        if editor["text"]:
            raise BridgeError("A draft is already present in WeChat")
        if not editor["states"].get("focused"):
            self.click(rect, editor)
        _, editor, _, _ = self.snapshot()
        if not editor["states"].get("focused") or editor["text"]:
            raise BridgeError("Could not verify focus on the empty WeChat editor")
        self.tool("type", text=text)
        for _ in range(10):
            rect, editor, button, _ = self.snapshot()
            if editor["text"] == text:
                break
            time.sleep(0.2)
        else:
            raise BridgeError("Could not verify the complete WeChat draft")
        self.click(rect, button)
        for _ in range(10):
            _, editor, _, after = self.snapshot()
            if not editor["text"] and ("outgoing", text) in new_rows(before, after):
                return
            time.sleep(0.3)
        raise BridgeError("Send outcome could not be confirmed. Check the chat before retrying.")


class TypertDshClient(DshClient):
    """Current DSH HTTP RPC over the existing authenticated browser session."""
    def __init__(self, base, cookie_file):
        super().__init__(base=base)
        self.cookie_file = cookie_file

    def rpc(self, method, payload=None, timeout=None):
        cookies = http.cookiejar.MozillaCookieJar(self.cookie_file)
        cookies.load()
        opener = urllib.request.build_opener(NoRedirect(), urllib.request.HTTPCookieProcessor(cookies))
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
            with opener.open(req, timeout=timeout or self.timeout) as response:
                result = json.load(response)["result"]
        except urllib.error.URLError as error:
            raise DshError(f"DSH {endpoint} failed: {error}") from error
        if not result["ok"]:
            error = result["error"]
            raise DshError(f"DSH {endpoint} failed: {error.get('code')}: {error.get('message')}")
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

    def prompt(self, session_id, text, mode="queue"):
        return self.rpc("session/prompt", {
            "requestId": str(uuid.uuid4()),
            "sessionId": session_id,
            "mode": mode,
            "content": [{"type": "text", "text": text}],
        })


def events(client, session):
    history = client.history(session, max_messages=400)
    return sorted(history.get("events", []), key=lambda entry: entry["event"]["seq"])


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
            return True, reply[-1].strip() if reply else ""
    return False, ""


def save_outbox_state(path, value):
    temporary = path.with_suffix(".progress-tmp")
    temporary.write_text(json.dumps(value), encoding="utf-8")
    temporary.replace(path)


def push_next(wx, directory):
    for item in sorted(directory.glob("*.json")):
        if item.name.endswith(".state.json"):
            continue
        state_path = item.with_suffix(".state.json")
        try:
            payload = json.loads(item.read_text(encoding="utf-8"))
            lines = [line.strip() for line in payload["text"].splitlines() if line.strip()]
            state = (json.loads(state_path.read_text(encoding="utf-8"))
                     if state_path.exists() else {"next": 0, "sending": False})
            index = state["next"]
            if state["sending"]:
                item.rename(item.with_suffix(".needs-review"))
                print(f"WeChat push needs delivery review: {item.name}", flush=True)
                return
            if not 0 <= index <= len(lines):
                raise ValueError("invalid delivery progress")
            for i in range(index, len(lines)):
                _, editor, _, _ = wx.snapshot()
                if editor["text"]:
                    raise BridgeError("WeChat editor contains a draft")
                save_outbox_state(state_path, {"next": i, "sending": True})
                wx.send_line(lines[i])
                save_outbox_state(state_path, {"next": i + 1, "sending": False})
            item.unlink()
            state_path.unlink(missing_ok=True)
            print(f"WeChat proactive push delivered: {item.name}", flush=True)
        except (KeyError, TypeError, ValueError) as error:
            item.rename(item.with_suffix(".needs-review"))
            print(f"Invalid WeChat push {item.name}: {type(error).__name__}", flush=True)
        return


def receive_one(client, session, entry, state, checkpoint, outbox, timeout):
    prompt = f'<wechat_private_message id="{entry["id"]}">\n{entry["text"]}\n</wechat_private_message>'
    if not entry.get("started"):
        session_info = client.get_session(session)
        if not session_info or session_info.get("running"):
            return
        history = events(client, session)
        entry["since"] = history[-1]["event"]["seq"] if history else -1
        entry["started"] = time.time()
        save_outbox_state(checkpoint, state)
        client.prompt(session, prompt)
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
    if client.get_session(session) is None:
        raise BridgeError("The configured DSH session is unavailable")
    _, _, _, previous = wx.snapshot()
    if check:
        if {direction for direction, _ in previous} != {"incoming", "outgoing"}:
            raise BridgeError("Show one incoming and one outgoing text message to verify direction selectors")
        print(f"WeChat chat and DSH session found. Visible text rows: {len(previous)}.")
        return
    outbox_path = os.environ.get("DSH_WX_OUTBOX")
    key = hashlib.sha256(json.dumps([session, settings["chat"]]).encode()).hexdigest()[:16]
    home = Path(os.environ.get("DSH_HOME", Path.home() / ".dsh"))
    outbox = Path(outbox_path) if outbox_path else home / "wxauto-selkies" / key
    outbox.mkdir(mode=0o700, parents=True, exist_ok=True)
    poll_interval = settings.get("pollSeconds", 3)
    task_timeout = settings.get("taskTimeout", 900)
    if not (1 <= poll_interval <= 60 and 10 <= task_timeout <= 3600):
        raise BridgeError("Set pollSeconds to 1–60 and taskTimeout to 10–3600")
    checkpoint = outbox / "inbox.state.json"
    if checkpoint.exists():
        state = json.loads(checkpoint.read_text(encoding="utf-8"))
    else:
        state = {"rows": previous, "pending": []}
        save_outbox_state(checkpoint, state)
    print("Linux WeChat bridge ready; resuming from the inbox checkpoint.", flush=True)
    last_error = None
    while True:
        time.sleep(poll_interval)
        try:
            _, _, _, current = wx.snapshot()
            previous = [tuple(row) for row in state["rows"]]
            if previous and not current:
                continue
            try:
                additions = new_rows(previous, current)
            except BridgeError:
                # Keep the saved cursor until an overlapping view returns.
                # A legacy baseline may be entirely gone after a long outage.
                if not state.get("gap") or [tuple(row) for row in state["gap"]] != current:
                    state["gap"] = current
                    save_outbox_state(checkpoint, state)
                    raise
                print("WeChat viewport gap: using the last stable snapshot as a new baseline.", flush=True)
                additions = []
            state.pop("gap", None)
            pending = state["pending"]
            pending.extend({"id": uuid.uuid4().hex, "text": text} for direction, text in additions
                           if direction == "incoming")
            changed = current != previous
            state["rows"] = current
            if changed:
                save_outbox_state(checkpoint, state)
            if pending:
                receive_one(client, session, pending[0], state, checkpoint, outbox, task_timeout)
            push_next(wx, outbox)
            last_error = None
        except (BridgeError, DshError, OSError) as error:
            if str(error) != last_error:
                print(f"WeChat bridge will retry: {error}", flush=True)
                last_error = str(error)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=os.environ.get("DSH_WX_SELKIES_CONFIG"))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--inspect", action="store_true")
    args = parser.parse_args()
    if not args.config:
        parser.error("set DSH_WX_SELKIES_CONFIG or pass --config")
    try:
        with open(args.config, encoding="utf-8-sig") as file:
            settings = json.load(file)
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
