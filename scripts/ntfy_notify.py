#!/usr/bin/env python3
"""Send a phone notification through ntfy.sh. Standard library only.

Usage: ntfy_notify.py done|done-default|done-quiet|needs-you|test "message"

The topic comes from the environment variable UB_NOTIFY_TOPIC and is never
printed. If it is unset, or the request fails, one line is printed and the
exit status is still 0, so a notification can never break or slow a session.
"""
import os
import sys
import urllib.request

TIMEOUT_SECONDS = 5

# kind -> (priority, tag, title)
KINDS = {
    "done": ("high", "white_check_mark", "Cloud: done"),
    "done-default": ("default", "white_check_mark", "Cloud: done"),
    "done-quiet": ("low", "white_check_mark", "Cloud: done"),
    "needs-you": ("urgent", "warning", "Cloud: needs you"),
    "test": ("default", "bell", "Cloud: notifier test"),
}


def main(argv):
    if len(argv) != 3 or argv[1] not in KINDS:
        print("ntfy: usage: ntfy_notify.py done|done-default|done-quiet|needs-you|test \"message\"")
        return 0
    topic = os.environ.get("UB_NOTIFY_TOPIC", "").strip()
    if not topic:
        print("ntfy: UB_NOTIFY_TOPIC is not set, nothing sent")
        return 0
    priority, tag, title = KINDS[argv[1]]
    request = urllib.request.Request(
        "https://ntfy.sh/" + topic,
        data=argv[2].encode("utf-8"),
        method="POST",
        headers={"Title": title, "Priority": priority, "Tags": tag},
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            print("ntfy: sent (%s), HTTP %s" % (argv[1], response.status))
    except Exception as exc:  # never fail, hang or slow a session
        code = getattr(exc, "code", None)
        print("ntfy: not sent, %s%s" % (type(exc).__name__, " HTTP %s" % code if code else ""))
    return 0


if __name__ == "__main__":
    try:
        main(sys.argv)
    except Exception:
        print("ntfy: not sent, unexpected error")
    sys.exit(0)
