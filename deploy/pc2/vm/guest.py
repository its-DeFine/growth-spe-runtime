#!/usr/bin/python3
"""Operator-side guest transport over the existing authenticated libvirt system connection."""
import base64
import json
import sys
import time
import uuid

import libvirt
import libvirt_qemu


def call(domain, command, **args):
    msg = json.dumps({"execute": command, "arguments": args})
    result = json.loads(libvirt_qemu.qemuAgentCommand(domain, msg, 20, 0))
    if "error" in result:
        raise RuntimeError(command + " failed: " + result["error"]["class"])
    return result["return"]


def execute(domain, argv, data=b"", timeout=240):
    request = {"path": argv[0], "arg": argv[1:], "capture-output": True}
    if data:
        request["input-data"] = base64.b64encode(data).decode("ascii")
    pid = call(domain, "guest-exec", **request)["pid"]
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = call(domain, "guest-exec-status", pid=pid)
        if status["exited"]:
            if status.get("out-truncated") or status.get("err-truncated"):
                raise RuntimeError("Guest output was truncated")
            return (status.get("exitcode", 128 + status.get("signal", 0)),
                    base64.b64decode(status.get("out-data", "")), base64.b64decode(status.get("err-data", "")))
        time.sleep(0.15)
    raise RuntimeError(f"Guest process {pid} still running after the wait limit")


def upload(domain, target):
    # Never overwrite. Publish a complete 0600 file in one link after all writes.
    temp = target + "." + uuid.uuid4().hex + ".partial"
    program = "import os,sys; os.close(os.open(sys.argv[1],os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600))"
    code, out, err = execute(domain, ["/usr/bin/python3", "-c", program, temp])
    if code:
        return code, out, err
    try:
        fd = call(domain, "guest-file-open", path=temp, mode="ab")
        try:
            while chunk := sys.stdin.buffer.read(65536):
                result = call(domain, "guest-file-write", handle=fd, **{"buf-b64": base64.b64encode(chunk).decode("ascii")})
                if result["count"] != len(chunk):
                    raise RuntimeError("Incomplete guest file write")
            call(domain, "guest-file-flush", handle=fd)
        finally:
            call(domain, "guest-file-close", handle=fd)
        return execute(domain, ["/usr/bin/ln", "-T", temp, target])
    finally:
        code, _, _ = execute(domain, ["/usr/bin/rm", "-f", "--", temp])
        if code:
            raise RuntimeError("Guest upload staging file could not be removed")



def main():
    if len(sys.argv) < 3:
        sys.exit("usage: guest.py DOMAIN /absolute/program [args...] | DOMAIN --put-new /absolute/file")
    conn = libvirt.open("qemu:///system")
    try:
        domain = conn.lookupByName(sys.argv[1])
        if sys.argv[2] == "--put-new":
            if len(sys.argv) != 4 or not sys.argv[3].startswith("/"):
                sys.exit("Supply the absolute destination for a new guest file")
            code, stdout, stderr = upload(domain, sys.argv[3])
        else:
            if not sys.argv[2].startswith("/"):
                sys.exit("Supply an absolute guest executable path")
            data = b"" if sys.stdin.isatty() else sys.stdin.buffer.read(256 * 1024 + 1)
            if len(data) > 256 * 1024:
                sys.exit("Command input exceeds 256 KiB. Use --put-new for installed files.")
            code, stdout, stderr = execute(domain, sys.argv[2:], data)
        sys.stdout.buffer.write(stdout)
        sys.stderr.buffer.write(stderr)
        sys.exit(code)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
