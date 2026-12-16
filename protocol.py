"""Wire format shared by the Mac agent and the PC viewer.

Every message is: 1 type byte, 4-byte big-endian length, payload.
  J = JSON control/input message.
  F = one JPEG of the whole screen.
  R = a changed part of the screen: x and y of its top-left corner in the last
      F frame (two big-endian uint16), then a JPEG to draw there. Sent only to
      viewers that put "regions": 1 in their "view" message.
  V = one H.264 picture: a flags byte (1 = key frame, decodable by itself),
      then the Annex-B data. Sent instead of F/R to viewers that put
      "video": 1 in their "view" message, when the agent can encode video.
      The viewer may send {"t": "key"} to ask for a fresh key frame.

  A = sound: 16-bit little-endian stereo samples at 48 kHz. Sent to viewers
      that put "audio": 1 in their "view" message, while video is in use and
      the viewer has sound switched on ({"t": "set", "audio": 1}).
  X = part of a file being transferred, either way: a 4-byte big-endian
      transfer number, then the data. A transfer is {"t": "file", "id", "name",
      "size"}, its X parts, then {"t": "file_end", "id"}; the receiver answers
      {"t": "file_done", "id", "name", "ok"}. {"t": "fetch"} asks the agent to
      send the files copied in Finder.

  M = the PC's microphone, viewer to agent, in the same format as A. The agent
      plays it into a virtual sound device on the Mac (BlackHole), which Mac
      apps can then pick as their microphone.

The agent describes the Mac in {"t": "info"}: its displays, the one being
shown, the resolutions that one offers and which is in use, and whether sound
is available. The viewer changes them with {"t": "set", "display": n},
{"t": "set", "mode": n} and {"t": "set", "audio": 0 or 1}.

A viewer that puts "hb": 1 in its "view" message sends {"t": "hb"} every two
seconds; the agent drops it after 15 seconds of silence. A newly paired viewer
replaces the one being served.
"""
import hashlib
import hmac
import json
import struct

PORT = 47800
VERSION = 1              # protocol version, checked when a viewer connects
APP_VERSION = "1.0.0"    # MacBridge release
DISCOVER = b"MACBRIDGE?"  # sent by UDP broadcast to the agent's port to find agents
MSG_JSON = b"J"
MSG_FRAME = b"F"
MSG_REGION = b"R"
MSG_VIDEO = b"V"
MSG_AUDIO = b"A"
MSG_FILE = b"X"
MSG_MIC = b"M"
FILE_CHUNK = 256 * 1024
AUDIO_RATE = 48000
MAX_LEN = 64 * 1024 * 1024
CLIP_MAX = 1_000_000  # longest clipboard text that is synced


def send_msg(sock, kind, payload):
    sock.sendall(kind + struct.pack(">I", len(payload)) + payload)


def send_json(sock, obj):
    send_msg(sock, MSG_JSON, json.dumps(obj, separators=(",", ":")).encode())


def recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("connection closed")
        buf += chunk
    return bytes(buf)


def recv_msg(sock):
    head = recv_exact(sock, 5)
    kind = head[:1]
    (length,) = struct.unpack(">I", head[1:])
    if length > MAX_LEN:
        raise ConnectionError("message too large")
    payload = recv_exact(sock, length)
    if kind == MSG_JSON:
        return kind, json.loads(payload)
    return kind, payload


def safe_name(name):
    """A file name from the other side, made safe to create in a folder."""
    name = str(name).replace("\\", "/").split("/")[-1].strip().strip(".")
    name = "".join(c for c in name if c.isprintable() and c not in '<>:"|?*')
    return name[:180] or "file"


def free_path(folder, name):
    """A path in folder for name that does not replace an existing file."""
    from pathlib import Path
    path = Path(folder) / safe_name(name)
    count = 1
    while path.exists():
        count += 1
        stem, dot, ext = safe_name(name).rpartition(".")
        path = Path(folder) / (f"{stem} ({count}).{ext}" if dot and stem else f"{safe_name(name)} ({count})")
    return path


def send_file(sock, lock, number, path, alive=lambda: True):
    """Send one file as a transfer; lock is held per part so pictures and
    input keep flowing between parts."""
    import os
    size = os.path.getsize(path)
    with lock:
        send_json(sock, {"t": "file", "id": number, "name": os.path.basename(path), "size": size})
    head = struct.pack(">I", number)
    with open(path, "rb") as source:
        while alive():
            part = source.read(FILE_CHUNK)
            if not part:
                break
            with lock:
                send_msg(sock, MSG_FILE, head + part)
    with lock:
        send_json(sock, {"t": "file_end", "id": number})


class FileInbox:
    """Receives transfers into a folder. Feed it every message that is not a
    picture; it returns a note such as ("saved", name) when there is news."""

    def __init__(self, folder):
        self.folder = folder
        self.open = {}  # transfer number -> (file object, temporary path, final name)

    def message(self, m):
        from pathlib import Path
        t = m.get("t")
        if t == "file":
            Path(self.folder).mkdir(parents=True, exist_ok=True)
            final = free_path(self.folder, m.get("name", "file"))
            part = final.with_name(final.name + ".part")
            self.open[int(m["id"])] = (open(part, "wb"), part, final)
            return ("started", final.name)
        if t == "file_end":
            entry = self.open.pop(int(m.get("id", -1)), None)
            if entry:
                handle, part, final = entry
                handle.close()
                part.replace(final)
                return ("saved", final.name)
        return None

    def part(self, payload):
        entry = self.open.get(struct.unpack(">I", payload[:4])[0]) if len(payload) >= 4 else None
        if entry:
            entry[0].write(payload[4:])

    def close(self):
        """Drop transfers that did not finish (the connection went away)."""
        for handle, part, _ in self.open.values():
            try:
                handle.close()
                part.unlink()
            except OSError:
                pass
        self.open = {}


class SoundBuffer:
    """Sound waiting to be played: filled from the network, emptied by the
    sound card. Keeps the delay short by dropping old sound if it piles up."""

    FRAME = 4  # bytes per stereo 16-bit sample

    def __init__(self, rate=AUDIO_RATE, start_ms=50, limit_ms=250):
        import threading
        self.lock = threading.Lock()
        self.data = bytearray()
        self.start = rate * start_ms // 1000 * self.FRAME
        self.limit = rate * limit_ms // 1000 * self.FRAME
        self.playing = False

    def push(self, sound):
        with self.lock:
            self.data += sound
            if len(self.data) > self.limit:  # fell behind: jump to the newest
                del self.data[:len(self.data) - self.start]
            if len(self.data) >= self.start:
                self.playing = True

    def pull(self, size):
        """Exactly size bytes, silence where there is nothing to play."""
        with self.lock:
            if not self.playing:
                return bytes(size)
            out = bytes(self.data[:size])
            del self.data[:size]
            if len(out) < size:  # ran dry: wait for a little to build up again
                self.playing = False
                out += bytes(size - len(out))
            return out

    def clear(self):
        with self.lock:
            self.data.clear()
            self.playing = False


def normalize_code(code):
    return code.replace("-", "").replace(" ", "").upper()


def auth_mac(code, role, nonce_hex, cert_der):
    """Proof of knowing the pairing code, bound to the TLS certificate in use.

    Binding to the certificate means someone relaying the connection with
    their own certificate cannot reuse the proof.
    """
    fingerprint = hashlib.sha256(cert_der).digest()
    msg = role.encode() + bytes.fromhex(nonce_hex) + fingerprint
    return hmac.new(normalize_code(code).encode(), msg, hashlib.sha256).hexdigest()


def discover(port=PORT, wait=1.2):
    """Ask the local network which machines run a MacBridge agent.

    Returns a list of {"name", "host", "addr", "port"}, one per agent that
    answered. Only works within one network segment; nothing secret is sent
    or returned."""
    import json as _json
    import socket as _socket
    import time as _time
    try:
        addresses = {info[4][0] for info in _socket.getaddrinfo(
            _socket.gethostname(), None, _socket.AF_INET)}
    except OSError:
        addresses = set()
    socks = []
    for address in addresses | {""}:  # every network card, plus the default route
        try:
            sock = _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM)
            sock.setsockopt(_socket.SOL_SOCKET, _socket.SO_BROADCAST, 1)
            sock.bind((address, 0))
            sock.setblocking(False)
            targets = {"255.255.255.255"}
            if address.count(".") == 3:
                targets.add(address.rsplit(".", 1)[0] + ".255")
            for target in targets:
                try:
                    sock.sendto(DISCOVER, (target, port))
                except OSError:
                    pass
            socks.append(sock)
        except OSError:
            pass
    found = {}
    end = _time.time() + wait
    while _time.time() < end:
        for sock in socks:
            try:
                data, sender = sock.recvfrom(2048)
                reply = _json.loads(data.decode("utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(reply, dict) and reply.get("t") == "macbridge":
                found[sender[0]] = {"name": str(reply.get("name") or sender[0])[:60],
                                    "host": str(reply.get("host") or "")[:120],
                                    "addr": sender[0],
                                    "port": int(reply.get("port") or port)}
        _time.sleep(0.05)
    for sock in socks:
        sock.close()
    unique = {}  # a machine reachable on two networks answers twice
    for machine in found.values():
        unique.setdefault((machine["name"], machine["host"]), machine)
    return sorted(unique.values(), key=lambda m: m["name"].lower())
