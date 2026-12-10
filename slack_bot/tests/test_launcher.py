"""Verify that a service started by a short-lived launcher owns its session."""
import json
import os
import signal
import subprocess
import sys
from pathlib import Path


def test_background_service_detaches_from_launcher(tmp_path):
    bot_dir = tmp_path / "slack_bot"
    bot_dir.mkdir()
    for name in ("codex_skills", "bin"):
        (tmp_path / name).mkdir()
    (tmp_path / "bin" / "python").symlink_to(sys.executable)
    launcher = bot_dir / "slack-bot"
    (bot_dir / "config.py").write_bytes((Path(__file__).resolve().parents[1] / "config.py").read_bytes())
    skill = tmp_path / "custom-skills" / "example"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: example\ndescription: example\n---\n")
    (bot_dir / ".env").write_text(f"CI_ANALYSIS_SKILLS_DIR={skill.parent}\n")
    launcher.write_bytes((Path(__file__).resolve().parents[1] / "slack-bot").read_bytes())
    (bot_dir / "app.py").write_text(
        "import json, os, time\n"
        "from pathlib import Path\n"
        "Path('identity.json').write_text(json.dumps({'pid': os.getpid(), "
        "'sid': os.getsid(0), 'pgid': os.getpgrp()}))\n"
        "while True: time.sleep(1)\n"
    )
    env = {**os.environ, "VIRTUAL_ENV": str(tmp_path),
           "PATH": str(tmp_path / "bin") + os.pathsep + os.environ["PATH"]}
    pid = None
    try:
        result = subprocess.run(["bash", str(launcher), "start"], env=env,
                                capture_output=True, text=True, timeout=10)
        assert result.returncode == 0, result.stderr + result.stdout
        pid = int((bot_dir / "out" / "app.pid").read_text())
        identity = json.loads((bot_dir / "identity.json").read_text())
        assert (tmp_path / ".agents/skills/example/SKILL.md").read_bytes() == (skill / "SKILL.md").read_bytes()
        assert identity == {"pid": pid, "sid": pid, "pgid": pid}
        assert identity["sid"] != os.getsid(0)
        # The launcher has exited, while the daemon remains alive.
        os.kill(pid, 0)
    finally:
        if pid:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
