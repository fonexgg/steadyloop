#!/usr/bin/env python3
import sys
import json
from pathlib import Path

sys.dont_write_bytecode = True

marker = Path(__file__).with_name('.steadyloop-install.json')
if marker.exists() and json.loads(marker.read_text()).get('state') == 'installing':
    args = sys.argv[1:]
    if args[:1] == ['--config']:
        args = args[2:]
    if args in (['version'], ['version', '--json'], ['--version']):
        from install import release_info
        release = release_info(marker.parent)
        print(json.dumps(release, indent=2) if '--json' in args else
              f"SteadyLoop {release['version']}; installation incomplete")
        raise SystemExit(0)
    print('SteadyLoop upgrade is incomplete. Run install PROJECT --upgrade from the shared master to finish it.', file=sys.stderr)
    raise SystemExit(2)

from runner import main


if __name__ == "__main__":
    raise SystemExit(main())
