"""Fixture-only rendered-mail transport; mounted/imported by qualified Stage A.

EMAIL_BACKEND = 'local_mail_backend.EmailBackend'
E2E_MAIL_CAPTURE_SOCKET is a fixture-only Django setting, not a product env API.
No fallback, content output, disk mail, SMTP, or background dispatcher.
"""

import json
import os
import re
import socket
import stat
import struct
import sys
import time

from django.conf import settings
from django.core.mail.backends.base import BaseEmailBackend

MAX_MAIL_FRAME = 256 * 1024
NONCE = r"[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}"


class Refused(ValueError):
    # The message stays the one constant refusal; the reason is a fixed word
    # (and, for owner checks, the two numeric uids) so a run log can tell a
    # wrong owner from a missing socket without any path, recipient or body.
    def __init__(self, reason):
        super().__init__("mail capture refused")
        self.reason = reason


def capture_owner():
    # The runner that binds the socket owns it. Without a declared owner the
    # backend's own uid must own it; a declared owner (the e2e stack's runner uid,
    # when the backend runs as another user) must be a plain non-negative int.
    owner = getattr(settings, "E2E_MAIL_CAPTURE_UID", None)
    if owner is None:
        return os.getuid()
    if type(owner) is not int or owner < 0:
        raise Refused("owner_setting")
    return owner


def owned_socket():
    path = getattr(settings, "E2E_MAIL_CAPTURE_SOCKET", "")
    owner = capture_owner()
    directory = os.path.dirname(path)
    match = re.fullmatch(r"e2e-mail-(" + NONCE + r")", os.path.basename(directory))
    if (
        not match
        or not os.path.isabs(path)
        or os.path.basename(path) != "mail.sock"
        or os.path.realpath(directory) != directory
        or path != os.path.join(directory, "mail.sock")
        or len(os.fsencode(path)) > 103
    ):
        raise Refused("socket_path")
    try:
        parent = os.lstat(directory)
    except OSError as error:
        raise Refused("dir_" + type(error).__name__) from None
    try:
        endpoint = os.lstat(path)
    except OSError as error:
        raise Refused("socket_" + type(error).__name__) from None
    if not stat.S_ISDIR(parent.st_mode) or stat.S_IMODE(parent.st_mode) != 0o700:
        raise Refused(f"dir_mode_{stat.S_IMODE(parent.st_mode):o}")
    if parent.st_uid != owner:
        raise Refused(f"dir_owner uid={parent.st_uid} expected={owner}")
    if not stat.S_ISSOCK(endpoint.st_mode) or stat.S_IMODE(endpoint.st_mode) != 0o600:
        raise Refused(f"socket_mode_{stat.S_IMODE(endpoint.st_mode):o}")
    if endpoint.st_uid != owner:
        raise Refused(f"socket_owner uid={endpoint.st_uid} expected={owner}")
    return path, match.group(1)


def event(name):
    # Value-free lifecycle line: a fixed event name, the process id and wall-clock ms.
    sys.stderr.write(
        f"MAIL_CAPTURE_EVENT {name} pid={os.getpid()} t={int(time.time() * 1000)}\n"
    )
    sys.stderr.flush()


class EmailBackend(BaseEmailBackend):
    def send_messages(self, email_messages):
        # Deliberately ignore fail_silently: transport failure is a fixture failure.
        event("backend_begin")
        try:
            path, _transport_nonce = owned_socket()
            count = 0
            for message in email_messages:
                # Directory nonce owns the fixed transport, not the mail identity.
                # The active memory-only session admits its EXACT recipient list;
                # no OK ACK means no delivery. No Django settings change per case.
                if (
                    len(message.to) != 1
                    or message.cc
                    or message.bcc
                    or message.attachments
                    or not re.fullmatch(
                        r"e2e-" + NONCE + r"-[a-z0-9-]+@example\.invalid", message.to[0]
                    )
                ):
                    raise Refused("recipient_shape")
                alternatives = list(getattr(message, "alternatives", []))
                if (
                    any(mimetype != "text/html" for _, mimetype in alternatives)
                    or len(alternatives) != 1
                ):
                    raise Refused("alternatives")
                # Actual rendered EmailMultiAlternatives parts, never a minted link.
                payload = json.dumps(
                    {
                        "to": message.to,
                        "cc": message.cc,
                        "bcc": message.bcc,
                        "from": message.from_email,
                        "replyTo": message.reply_to,
                        "subject": message.subject,
                        "text": message.body,
                        "html": alternatives[0][0],
                    },
                    ensure_ascii=True,
                    separators=(",", ":"),
                ).encode("utf-8")
                if not 0 < len(payload) <= MAX_MAIL_FRAME:
                    raise Refused("frame_size")
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                    client.settimeout(3)
                    try:
                        client.connect(path)
                    except OSError as error:
                        raise Refused("connect_" + type(error).__name__) from None
                    client.sendall(struct.pack("!I", len(payload)) + payload)
                    client.shutdown(socket.SHUT_WR)
                    ack = b""
                    while len(ack) <= 3:
                        part = client.recv(4 - len(ack))
                        if not part:
                            break
                        ack += part
                    if ack != b"OK\n":
                        raise Refused(f"ack_{len(ack)}_bytes")
                event("backend_sent")
                count += 1
            return count
        except Exception as error:  # noqa: BLE001
            # Never expose rendered bodies, recipient, path or exception arguments:
            # the log line carries a fixed reason word or the exception class only.
            reason = (
                error.reason
                if isinstance(error, Refused)
                else "error_" + type(error).__name__
            )
            sys.stderr.write(f"mail_capture_backend_refused reason={reason}\n")
            event("backend_refused")
            raise ValueError("mail capture refused") from None
