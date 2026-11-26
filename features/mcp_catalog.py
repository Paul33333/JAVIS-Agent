"""
常用连接器 — the remote MCP servers offered for one-click adding on the
连接器 page. Data only; adding one goes through the same validation, test
and OAuth flow as a hand-entered connector.

Every entry was probed live on 2026-11-03 (mcp_connectors.test_server):
  auth=oauth  → 401 with OAuth metadata AND dynamic client registration
                (a server without registration, e.g. Asana, is left out —
                its sign-in could not work);
  auth=none   → connected and listed tools without any credential;
  auth=token  → needs a personal token in a header (GitHub: OAuth there
                has no dynamic registration).
`sandbox_only`: the backend in mainland China cannot reach it (connection
reset); 测试连接 verifies it from a sandbox, where the agent calls it.
Re-probe before adding entries — URLs and auth change.
"""

from typing import Any, Dict, List, Optional

CATALOG: List[Dict[str, Any]] = [
    {"id": "notion", "title": "Notion", "url": "https://mcp.notion.com/mcp", "auth": "oauth",
     "category": "工作协作", "description": "搜索、阅读和编辑你的 Notion 页面与数据库"},
    {"id": "linear", "title": "Linear", "url": "https://mcp.linear.app/mcp", "auth": "oauth",
     "category": "工作协作", "description": "查看和管理 Linear 的 issue、项目与迭代"},
    {"id": "atlassian", "title": "Atlassian", "url": "https://mcp.atlassian.com/v1/mcp", "auth": "oauth",
     "category": "工作协作", "description": "查询 Jira 工单和 Confluence 文档"},
    {"id": "sentry", "title": "Sentry", "url": "https://mcp.sentry.dev/mcp", "auth": "oauth",
     "category": "工作协作", "description": "查看错误、事件和项目状态"},
    {"id": "github", "title": "GitHub", "url": "https://api.githubcopilot.com/mcp/", "auth": "token",
     "category": "工作协作", "description": "仓库、issue、PR 与代码搜索",
     "sandbox_only": True,
     "token": {"header": "Authorization", "format": "Bearer {value}",
               "hint": "GitHub 个人访问令牌（Fine-grained token，按需勾选仓库和权限）",
               "help_url": "https://github.com/settings/personal-access-tokens"}},
    {"id": "deepwiki", "title": "DeepWiki", "url": "https://mcp.deepwiki.com/mcp", "auth": "none",
     "category": "资料与文档", "description": "阅读任意公开 GitHub 仓库的 AI 文档，并就代码库提问"},
    {"id": "context7", "title": "Context7", "url": "https://mcp.context7.com/mcp", "auth": "none",
     "category": "资料与文档", "description": "查询开源库和框架的最新文档与代码示例"},
    {"id": "huggingface", "title": "Hugging Face", "url": "https://huggingface.co/mcp", "auth": "none",
     "category": "资料与文档", "description": "搜索模型、数据集、Space 和论文"},
    {"id": "exa", "title": "Exa", "url": "https://mcp.exa.ai/mcp", "auth": "none",
     "category": "资料与文档", "description": "面向 AI 的网页搜索和正文抓取（免费额度）"},
    {"id": "ms-learn", "title": "Microsoft Learn", "url": "https://learn.microsoft.com/api/mcp", "auth": "none",
     "category": "资料与文档", "description": "搜索微软官方文档和代码示例（Azure、.NET、Microsoft 365 等）"},
]


def get(entry_id: str) -> Optional[Dict[str, Any]]:
    return next((e for e in CATALOG if e["id"] == entry_id), None)
