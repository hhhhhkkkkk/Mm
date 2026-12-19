#!/usr/bin/env python3
"""Muse Control relay: Muse49 <-> phone command queue. Stdlib only.

Env: RELAY_AGENT_TOKEN, RELAY_PHONE_TOKEN, PORT (default 8765).
Agent endpoints (Bearer agent token):
  POST /cmd {type, params} -> {id}
  GET  /result?id=..&wait=25 -> {done, ok, result|error}
  GET  /messages?wait=25 -> {messages:[{kind,text,at}]} (drains)
  POST /reply {text} -> shown as bubble beside the cat on the phone
  GET  /frame -> latest live frame {seq, age_ms, data_base64, ...} or 404
  GET  /status -> {phone_last_seen, pending}
Phone endpoints (Bearer phone token):
  GET  /phone/poll?wait=25 -> {command:{id,type,params}|null}
  POST /phone/result {id, ok, result|error}
  POST /phone/message {kind, text}
  POST /phone/frame {data_base64, image_width, ...} (live frame, changed only)
GET /health -> {ok:true}
"""
import hashlib, json, os, secrets, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

AGENT = os.environ.get("RELAY_AGENT_TOKEN", "")
PHONE = os.environ.get("RELAY_PHONE_TOKEN", "")
# SHA256 hashes of the default tokens, so the relay also works without env.
AGENT_HASH = "dadff32bbf2c1f9271356776d2fc3059c102ac534bf2868d9a9ac04860251a7b"
PHONE_HASH = "bc01b51083234caeec3802727f450b75ece0d0a239e97418f57179180c1722b8"
COMMAND_TYPES = {"screen", "tap", "swipe", "type", "key", "open_app", "status", "screen_tree", "tap_text"}

cond = threading.Condition()
commands = []          # pending for phone
results = {}           # id -> {ok, result|error, at}
messages = []          # user orders from phone
replies = []           # Muse49 text replies shown on phone
phone_last_seen = 0.0
latest_frame = None    # {seq, received_at, ...frame fields}
frame_seq = 0


def now():
    return time.time()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    wbufsize = 0

    def log_message(self, *a):
        pass

    def send_json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def auth(self, token, token_hash=""):
        given = self.headers.get("Authorization", "")
        if not given.startswith("Bearer "):
            return False
        presented = given[7:]
        if token:  # env token takes priority
            return secrets.compare_digest(presented, token)
        digest = hashlib.sha256(presented.encode()).hexdigest()
        return bool(token_hash) and secrets.compare_digest(digest, token_hash)

    def body_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > 2_000_000:
            raise ValueError("body too large")
        raw = self.rfile.read(length) if length else b"{}"
        return json.loads(raw.decode() or "{}")

    def do_GET(self):
        global phone_last_seen
        u = urlparse(self.path)
        q = parse_qs(u.query)
        wait = min(30.0, max(0.0, float(q.get("wait", ["0"])[0] or 0)))
        if u.path == "/health":
            return self.send_json(200, {"ok": True})
        if u.path == "/phone/poll":
            if not self.auth(PHONE, PHONE_HASH):
                return self.send_json(401, {"error": "unauthorized"})
            deadline = now() + wait
            with cond:
                phone_last_seen = now()
                while not commands and now() < deadline:
                    cond.wait(timeout=max(0.1, deadline - now()))
                    phone_last_seen = now()
                cmd = commands.pop(0) if commands else None
            return self.send_json(200, {"command": cmd})
        if u.path == "/phone/reply-poll":
            if not self.auth(PHONE, PHONE_HASH):
                return self.send_json(401, {"error": "unauthorized"})
            deadline = now() + wait
            with cond:
                phone_last_seen = now()
                while not replies and now() < deadline:
                    cond.wait(timeout=max(0.1, deadline - now()))
                    phone_last_seen = now()
                reply = replies.pop(0) if replies else None
            return self.send_json(200, {"reply": reply})
        if not self.auth(AGENT, AGENT_HASH):
            return self.send_json(401, {"error": "unauthorized"})
        if u.path == "/status":
            with cond:
                return self.send_json(200, {
                    "phone_last_seen": phone_last_seen or None,
                    "phone_online": bool(phone_last_seen and now() - phone_last_seen < 40),
                    "pending": len(commands),
                    "messages_waiting": len(messages), "replies_waiting": len(replies),
                    "frame_seq": frame_seq,
                    "frame_age_ms": int((now() - latest_frame["received_at"]) * 1000)
                        if latest_frame else None,
                })
        if u.path == "/frame":
            with cond:
                f = latest_frame
            if not f:
                return self.send_json(404, {"error": "no frame yet"})
            return self.send_json(200, {**f, "age_ms": int((now() - f["received_at"]) * 1000)})
        if u.path == "/result":
            cid = q.get("id", [""])[0]
            deadline = now() + wait
            with cond:
                while cid not in results and now() < deadline:
                    cond.wait(timeout=max(0.1, deadline - now()))
                r = results.get(cid)
            if r is None:
                return self.send_json(200, {"done": False})
            return self.send_json(200, {"done": True, **r})
        if u.path == "/messages":
            deadline = now() + wait
            with cond:
                while not messages and now() < deadline:
                    cond.wait(timeout=max(0.1, deadline - now()))
                out = messages[:]
                messages.clear()
            return self.send_json(200, {"messages": out})
        return self.send_json(404, {"error": "not found"})

    def do_POST(self):
        global phone_last_seen, latest_frame, frame_seq
        u = urlparse(self.path)
        try:
            data = self.body_json()
        except Exception:
            return self.send_json(400, {"error": "bad json"})
        if u.path.startswith("/phone/"):
            if not self.auth(PHONE, PHONE_HASH):
                return self.send_json(401, {"error": "unauthorized"})
            with cond:
                phone_last_seen = now()
                if u.path == "/phone/result":
                    cid = str(data.get("id", ""))
                    if not cid:
                        return self.send_json(400, {"error": "id required"})
                    results[cid] = {
                        "ok": bool(data.get("ok")),
                        "result": data.get("result"),
                        "error": data.get("error"),
                        "at": now(),
                    }
                    # keep memory bounded
                    while len(results) > 50:
                        results.pop(next(iter(results)))
                    cond.notify_all()
                    return self.send_json(200, {"ok": True})
                if u.path == "/phone/frame":
                    if data.get("blocked"):
                        latest_frame = None
                        return self.send_json(200, {"ok": True, "blocked": True})
                    b64 = str(data.get("data_base64", ""))
                    if not b64 or len(b64) > 400_000:
                        return self.send_json(400, {"error": "bad frame"})
                    frame_seq += 1
                    latest_frame = {
                        "seq": frame_seq, "received_at": now(),
                        "format": "jpeg-base64", "mime_type": "image/jpeg",
                        "data_base64": b64,
                        "image_width": data.get("image_width"),
                        "image_height": data.get("image_height"),
                        "screen_width": data.get("screen_width"),
                        "screen_height": data.get("screen_height"),
                        "package": str(data.get("package", ""))[:200],
                        "coordinate_space": "0..1000",
                    }
                    return self.send_json(200, {"ok": True, "seq": frame_seq})
                if u.path == "/phone/message":
                    text = str(data.get("text", "")).strip()[:4000]
                    if not text:
                        return self.send_json(400, {"error": "text required"})
                    messages.append({"kind": str(data.get("kind", "type"))[:20],
                                     "text": text, "at": now()})
                    cond.notify_all()
                    return self.send_json(200, {"ok": True})
            return self.send_json(404, {"error": "not found"})
        if not self.auth(AGENT, AGENT_HASH):
            return self.send_json(401, {"error": "unauthorized"})
        if u.path == "/reply":
            text = str(data.get("text", "")).strip()[:2000]
            if not text:
                return self.send_json(400, {"error": "text required"})
            with cond:
                replies.append({"text": text, "at": now()})
                cond.notify_all()
            return self.send_json(200, {"ok": True})
        if u.path == "/cmd":
            ctype = str(data.get("type", ""))
            if ctype not in COMMAND_TYPES:
                return self.send_json(400, {"error": "bad type"})
            params = data.get("params") or {}
            if not isinstance(params, dict):
                return self.send_json(400, {"error": "params must be object"})
            cid = secrets.token_hex(8)
            with cond:
                commands.append({"id": cid, "type": ctype, "params": params, "at": now()})
                cond.notify_all()
            return self.send_json(200, {"id": cid})
        return self.send_json(404, {"error": "not found"})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8765"))
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
