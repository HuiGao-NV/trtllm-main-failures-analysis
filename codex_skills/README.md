# Codex skills

Codex-format copies of `../skills/` (SKILL.md + `scripts/` + `references/`, plus
`agents/openai.yaml` UI metadata). The Claude subagents in `../agents/` are
converted to playbooks under
`trtllm-main-failures-analysis/references/agents/`, which the skill instructs
Codex to follow inline or hand to a subagent.

Install: `cp -r codex_skills/* ~/.codex/skills/` (or symlink each folder).
These are generated from `skills/` + `agents/`; edit the Claude originals and
re-convert rather than diverging.

Runtime: use Python 3.10 or newer for the analysis scripts. Check `python3 --version`
first; if it is older, invoke a newer interpreter explicitly (for example,
`~/.local/bin/python3.12`). The analysis scripts use the Python standard library
and the GitHub CLI (`gh`); live queries also require the NVIDIA network.

`agents/openai.yaml` is optional UI metadata. The source live-data evaluation
prompts remain in `../skills/trtllm-main-failures-analysis/evals/evals.json`.
