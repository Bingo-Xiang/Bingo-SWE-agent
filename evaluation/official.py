"""Run the unmodified official CLI. Windows must transfer Linux files without CRLF conversion."""

import os
import runpy
from pathlib import Path

if __name__ == "__main__":
    if os.name == "nt":
        original = Path.write_text

        def linux_files(self: Path, data: str, *args, **kwargs):
            if self.name in {"patch.diff", "eval.sh"}:
                kwargs["newline"] = "\n"
            return original(self, data, *args, **kwargs)

        Path.write_text = linux_files
    runpy.run_module("swebench.harness.run_evaluation", run_name="__main__")
