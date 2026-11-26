"""Host sub-agent mode: host-built sub-agent prompts list the sandbox's skills (the
in-sandbox CLI lists /home/user/skills itself; here one probe command reads
TODO.md and every SKILL.md head together)."""

import subprocess

from agent import subagent_host as h


def _run_probe(root, mcp_config=None):
    cmd = "echo '- [ ] step'; " + h._SKILLS_PROBE.replace("/home/user/skills", str(root)).replace(
        h._CLI.MCP_CONFIG, str(mcp_config or root / "no-mcp.json"))
    return subprocess.run(["bash", "-c", cmd], capture_output=True, text=True)


def test_probe_lists_skills_and_keeps_todo(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "SKILL.md").write_text("---\nname: a\ndescription: >\n  one\n  two\n---\nbody")
    (tmp_path / "b").mkdir()
    (tmp_path / "b" / "SKILL.md").write_text("no frontmatter")
    todo, entries, mcp_text = h._split_skills_probe(_run_probe(tmp_path).stdout)
    assert mcp_text == ""
    assert todo.strip() == "- [ ] step"
    assert entries == [("a", "one two"), ("b", "")]
    block = h._CLI.skills_prompt_block(entries)
    assert "**a** — one two" in block and "pip install -q -r" in block


def test_probe_without_skills_is_harmless(tmp_path):
    r = _run_probe(tmp_path / "none")
    assert r.returncode == 0
    assert h._split_skills_probe(r.stdout) == ("- [ ] step\n", [], "")
    assert h._CLI.skills_prompt_block([]) == ""
    assert h._CLI.mcp_prompt_block("") == ""


def test_probe_reads_the_mcp_connector_list(tmp_path):
    """The host-built sub-agent prompt lists the turn's MCP connectors, from
    the same servers.json `dra-mcp` reads."""
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "SKILL.md").write_text("---\nname: a\ndescription: one\n---\nbody")
    cfg = tmp_path / "servers.json"
    cfg.write_text('{"servers": [{"name": "github", "url": "https://x.example/mcp", '
                   '"description": "Issues and PRs"}]}')
    todo, entries, mcp_text = h._split_skills_probe(_run_probe(tmp_path, cfg).stdout)
    assert todo.strip() == "- [ ] step"
    assert entries == [("a", "one")]
    block = h._CLI.mcp_prompt_block(mcp_text)
    assert "**github** — Issues and PRs" in block and "dra-mcp tools SERVER" in block
    assert "https://x.example" not in block
