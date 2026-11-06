"""The deployed web job's entry: ``python -m gnomon.web_entry`` (Team Room S1a, fix round 1, P1-1).

The launchd plist used to run ``python -m uvicorn backend.server:app --app-dir <tree>/web --host 127.0.0.1 --port 8770``, which never
calls ``web/backend/server.py main()``: the network listener, the wildcard and tunnel refusals and ``proxy_headers=False`` live only
there. The plist now runs this module, which puts the tree's own ``web`` directory on ``sys.path`` (the tree this file is in, as
``--app-dir`` named it), imports ``backend.server`` (the same module name the CLI form imported, so there is one app) and calls
``main()``. Nothing else happens here. The go-live row ``web.entry`` (tools/golive_smoke.py) fails any other start of the live job.
"""
from __future__ import annotations

import os
import sys

WEB_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web")


def run() -> None:
    if WEB_DIR not in sys.path:
        sys.path.insert(0, WEB_DIR)
    from backend import server

    server.main()


if __name__ == "__main__":
    run()
