#!/usr/bin/env python3
"""
dra-tools - List all available CLI tools in the sandbox.
"""

import argparse

TOOLS = [
    {"command": "dra-search", "description": "Search the web using Tavily API",
     "usage": 'dra-search "query" [--time-range day|week|month|year] [--max-results N] [--include-domains a.org,b.com] [--exclude-domains c.com] [--exact-match] [--output text|json]'},
    {"command": "dra-open-url", "description": "Extract content from a URL using Tavily API",
     "usage": 'dra-open-url "URL" [--max-chars N] [--output text|json]'},
    {"command": "dra-subagent", "description": "Delegate tasks to sub-agents (runs locally, calls LLM API directly)",
     "usage": 'dra-subagent <agent_name> --task "task" [--context "ctx"] [--output text|json] [--background]'},
    {"command": "dra-agents", "description": "Manage this turn's background sub-agents (main agent only; standalone command)",
     "usage": 'dra-agents list | wait [NAME...] [--all] [--timeout S] | result NAME | cancel NAME | send NAME "message"'},
    {"command": "dra-look", "description": "See image file(s) with your own vision (png/jpeg/webp/gif/bmp)",
     "usage": 'dra-look <path> [path...]   # ordinary command: relative paths, globs, && and pipes all work'},
    {"command": "dra-computer-use", "description": "GUI sub-agent driving a virtual Ubuntu desktop (browser, clicks, forms, downloads). Not in Javis's main line: start a dra-task for GUI work",
     "usage": 'dra-computer-use <name> --task "..." [--context "ctx"] [--timeout SECONDS]'},
    {"command": "dra-desktop", "description": "One virtual-desktop action you control directly (a fresh screenshot comes back). Not in Javis's main line: start a dra-task for GUI work",
     "usage": 'dra-desktop screenshot | open-url URL | click X Y | type "text" | press KEY | scroll up|down [N] | drag X Y X2 Y2 | launch APP | status | ask-human "instruction"'},
    {"command": "dra-ask", "description": "Ask the user a clarifying question and wait for their answer (main agent only; standalone command)",
     "usage": 'dra-ask "question" [--options "A|B|C"] [--timeout SECONDS] [--default "fallback answer"]'},
    {"command": "dra-schedule", "description": "Propose a scheduled task to the user — created only when they confirm the card — or list their tasks (main agent only; standalone command)",
     "usage": 'dra-schedule list | propose --name NAME (--prompt TEXT | --prompt-file F) (--daily HH:MM | --weekly DAYS@HH:MM | --monthly D@HH:MM | --once YYYY-MM-DDTHH:MM | --every Nh) [--mode new|continue]'},
    {"command": "dra-mcp", "description": "Use the user's MCP connectors (remote MCP servers); credentials are added by the network proxy",
     "usage": "dra-mcp servers | tools SERVER | schema SERVER TOOL | call SERVER TOOL '{\"arg\": \"value\"}' [--args-file F]"},
    {"command": "dra-notify", "description": "Send the owner a notice: a desktop notification in their web UI (Javis main line only; standalone command)",
     "usage": 'dra-notify "message"'},
    {"command": "dra-watch", "description": "Watch a URL / JSON API / RSS feed for a condition without model calls; a hit starts a turn (Javis main line only)",
     "usage": 'dra-watch test|add --url URL [--json PATH|--regex RE] [--above N|--below N|--contains T|--changed] [--every 30m] [--once] "note" | add --feed URL "note" | list | cancel ID'},
    {"command": "dra-later", "description": "Set a follow-up for yourself; it comes back as a [定时提醒] turn (Javis main line only)",
     "usage": 'dra-later --at "YYYY-MM-DD HH:MM" "note" | --in 2h "note" | list | cancel ID'},
    {"command": "dra-task", "description": "Hand long work to a background task with its own conversation and workspace; its end comes back as a [任务完成] turn (Javis main line only)",
     "usage": 'dra-task start --title "…" [--project NAME] [--file PATH]… "brief" | --brief-file F | list | result ID | cancel ID | retry ID | files ID [DIR] | get ID PATH… | send ID [--file PATH]… "message" | answer ID [--file PATH]… "text" | ask-owner ID'},
    {"command": "dra-tools", "description": "List all available CLI tools (this command)", "usage": "dra-tools"},
    {"command": "python3", "description": "Execute Python code directly in the sandbox",
     "usage": 'python3 -c "print(1+1)" or python3 script.py'},
    {"command": "bash / shell", "description": "Run arbitrary shell commands, pipes, redirects, background jobs",
     "usage": 'ls -la | grep .py    or    cmd1 & cmd2 & wait'},
]

def main():
    parser = argparse.ArgumentParser(prog="dra-tools", description="List all available CLI tools.")
    parser.parse_args()
    print("=" * 70)
    print("  CLI tools in this sandbox")
    print("=" * 70)
    for t in TOOLS:
        print(f"\n  {t['command']}")
        print(f"    {t['description']}")
        print(f"    Usage: {t['usage']}")
    print("\nTips:")
    print("  - Use --help on any dra-* command for full parameter details.")
    print("  - Use & and wait for parallel execution.")
    print("  - Sub-agent names are free-form: pick names that match the expertise needed.")
    print("  - Sub-agents run locally in the sandbox — no public URL required.")
    print("\n" + "=" * 70)

if __name__ == "__main__":
    main()
