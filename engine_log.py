"""Run the engine behind a size-capped log.

Kept in its own process so the log keeps draining and rotating even if the
manager exits. The engine's own command line is passed unchanged after '--'.

    python engine_log.py --port 8090 -- <engine python> -m server ...
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.append(str(ROOT))


def main(argv):
    if len(argv) < 4 or argv[1] != '--port' or argv[3] != '--':
        return 2
    try:
        port = int(argv[2])
    except ValueError:
        return 2
    if not 1 <= port <= 65535 or len(argv) <= 4:
        return 2
    import subprocess
    from golden_engine import capped_log

    writer = capped_log(port)
    child = subprocess.Popen(argv[4:], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, bufsize=0, shell=False,
                             env=os.environ.copy())
    try:
        while True:
            chunk = child.stdout.read(65536)
            if not chunk:
                break
            writer.write(chunk)
    except (OSError, ValueError):
        pass
    finally:
        writer.close()
    return child.wait()


if __name__ == '__main__':
    try:
        sys.exit(main(sys.argv))
    except KeyboardInterrupt:
        sys.exit(130)
