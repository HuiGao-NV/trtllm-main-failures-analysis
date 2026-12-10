"""Load shared, standalone helpers from the repository's Codex skill source."""
from functools import lru_cache
import importlib.util
from pathlib import Path
import sys


@lru_cache(maxsize=None)
def load_skill_script(name):
    if name not in {'slack_message_preview', 'github_evidence', 'inspect_repair_bot'}:
        raise ValueError('Unsupported shared skill helper')
    directory = Path(__file__).resolve().parents[1] / 'codex_skills/trtllm-main-failures-analysis/scripts'
    # Existing skill helpers use sibling imports when invoked directly by Python.
    if str(directory) not in sys.path:
        sys.path.insert(0, str(directory))
    spec = importlib.util.spec_from_file_location('_ci_skill_' + name, directory / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
