"""`patchbay poll` runs without the web extra (#783)."""

import subprocess
import sys


def test_a_poll_imports_without_the_web_extra():
    code = ("import sys\n"
            "sys.modules['markupsafe'] = sys.modules['jinja2'] = None\n"
            "import patchbay.poll, patchbay.source_view\n")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
