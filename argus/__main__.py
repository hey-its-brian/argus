"""Usage: python -m argus [serve | reset-password | sample <system-id>]"""

import os
import sys
import time
from pathlib import Path

from .db import DB


def main() -> int:
    if hasattr(time, "tzset"):
        time.tzset()
    config = Path(os.environ.get("ARGUS_CONFIG_DIR", "/config"))
    command = sys.argv[1] if len(sys.argv) > 1 else "serve"
    if command == "reset-password":
        db = DB(config / "argus.db")
        db.run("DELETE FROM settings WHERE key = 'password'")
        db.run("DELETE FROM sessions")
        print("The password is cleared. Open Argus in a browser to set a new one.")
        return 0
    if command == "sample" and len(sys.argv) == 3:
        return sample(config, sys.argv[2])
    if command != "serve":
        print(__doc__)
        return 2

    import uvicorn

    from .engine import App
    from .server import create

    os.umask(0o027)
    demo = os.environ.get("ARGUS_DEMO", "") not in ("", "0")
    uvicorn.run(
        create(App(config, demo=demo)), host="0.0.0.0", port=int(os.environ.get("ARGUS_PORT", 8585)),
        log_level="warning", access_log=False, server_header=False,
    )
    return 0


def sample(config: Path, sid: str) -> int:
    """Poll one system once and save its raw answers, cleaned, under <config>/samples/<system-id>/."""
    from . import sample as sampler
    from .engine import App
    from .net import Problem

    app = App(config)
    try:
        paths = sampler.take(app, sid)
    except KeyError:
        print(f"There is no system '{sid}'. There are: {', '.join(s['id'] for s in app.systems())}")
        return 2
    except Problem as e:
        print(f"The poll failed: {e}\nWhat was answered before that is in {config / 'samples' / sid}")
        return 1
    print(f"Saved {len(paths)} answers to {config / 'samples' / sid}. Private values were removed, but read them before sharing.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
