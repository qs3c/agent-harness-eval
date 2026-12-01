"""Build a generic platform container; native agents come from local Releases."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from agent_harness_eval.platform_agents.runtime import prepare_runtime

parser = argparse.ArgumentParser()
parser.add_argument("--root", type=Path, default=Path.cwd())
args = parser.parse_args()
# This container has no user agent or user source baked into it.
record = prepare_runtime(args.root)
print(json.dumps(record))
