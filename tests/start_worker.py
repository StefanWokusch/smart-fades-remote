"""Only used inside the isolated Docker test network."""
import os
import runpy
from pathlib import Path
assert os.getenv("SF_ISOLATED_TEST") == "1", "Only use in an isolated test network"
path = Path("/tmp/sf-lab-token")
path.write_text("test" * 10)
os.environ["SF_TOKEN_FILE"] = str(path)
runpy.run_path("/lab/worker.py", run_name="__main__")
