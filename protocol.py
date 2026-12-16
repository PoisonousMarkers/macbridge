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

A viewer that puts "hb": 1 in its "view" message sends {"t": "hb"} every two
seconds; the agent drops it after 15 seconds of silence. A newly paired viewer
replaces the one being served.
"""
import hashlib
import hmac
import json
import struct

PORT = 47800
VERSION = 1
MSG_JSON = b"J"
MSG_FRAME = b"F"
MSG_REGION = b"R"
MSG_VIDEO = b"V"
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
