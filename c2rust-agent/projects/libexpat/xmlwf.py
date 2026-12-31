"""Run test_xmlwf.py and expose the child results its assertions only sample."""

import os
import runpy
import subprocess
import sys
from unittest.mock import patch

original_run = subprocess.run


def trace(command, **kwargs):
    result = original_run(command, **kwargs)
    if command[0] == "xmlwf":
        out, err = result.stdout, result.stderr
        # The suite generates random file and directory names on each run.
        for i, arg in enumerate(command):
            if os.path.isabs(arg):
                out = out.replace(arg, f"<arg{i}>")
                err = err.replace(arg, f"<arg{i}>")
        print(result.returncode, repr(out), repr(err))
    return result


sys.argv = sys.argv[1:]
with patch.object(subprocess, "run", trace):
    runpy.run_path(sys.argv[0], run_name="__main__")
