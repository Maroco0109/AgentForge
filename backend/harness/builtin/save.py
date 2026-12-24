"""Runs inside the container: write one file to the conversation's output folder."""

import json
import os
import sys

request = json.load(sys.stdin)
target = f"/out/{request['filename']}"
part = f"/out/.{request['token']}.part"
flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
try:
    # The final name appears only when the content is complete.
    with os.fdopen(os.open(part, flags, 0o644), "w", encoding="utf-8", newline="") as handle:
        handle.write(request["text"])
    if request["replace"]:
        # A rename replaces a link itself instead of writing through it.
        os.replace(part, target)
    else:
        os.link(part, target)
except FileExistsError:
    print(json.dumps({"saved": False, "reason": "exists"}))
    raise SystemExit
finally:
    if os.path.lexists(part):
        os.unlink(part)
print(json.dumps({"saved": True}))
