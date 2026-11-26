"""
Skills (技能) — packaged procedures the agent loads when a task fits.

A skill is a folder in the Agent Skills format:

  <name>/
  ├── SKILL.md        YAML frontmatter (`name`, `description`) + Markdown
  │                   instructions
  ├── scripts/        optional — run in the sandbox
  ├── references/     optional — read on demand
  └── assets/         optional — templates, styles, …

Two sources: built-in skills ship with the code (`builtin_skills/`, on by
default, a user may switch one off), and the user's own (DB: `skills` +
`skill_files`), created in the app or imported from a zip / `.skill` archive.

How a turn sees them (`skills_context`, read fresh at turn start like memory
and the project context): the enabled set is mirrored READ-ONLY into the
sandbox's `skills/` (never snapshotted — the DB / the code is the truth), and
the system prompt lists only each skill's name, description and path. The
agent `cat`s a SKILL.md when its description matches the task (progressive
disclosure — the same pattern the memory listing uses). A skill the user
picks in the composer is not left to chance: its SKILL.md is put into that
turn's question (`invoke_note`).

Trust: a skill is high-authority instructions plus code, so nothing in the
sandbox can change a stored one — the mirror is `chmod a-w`, edit_file refuses
managed dirs, and sandbox output has no channel to the DB. Only the user
creates, imports or edits skills (management API).
"""

import io
import os
import posixpath
import re
import stat
import zipfile
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import yaml

from core import db
from core.config import config, logger, redact_secret_bytes

SKILL_FILE = "SKILL.md"
# A skill's Python deps, installed by the agent on first use (never at mirror
# time — a turn that does not use the skill should not pay for it).
REQUIREMENTS_FILE = "requirements.txt"
# Where the agent writes a skill draft (skill-creator); the user saves it.
DRAFT_PREFIX = "outputs/skills/"
NAME_MAX_CHARS = 64
DESCRIPTION_MAX_CHARS = 1024
PATH_MAX_CHARS = 200
PATH_MAX_DEPTH = 8
# Spec: lowercase letters, digits and single hyphens, not at either end.
_NAME_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
# Archive noise skipped silently (macOS Finder zips, VCS dirs, editor junk).
_IGNORED_SEGMENTS = {"__MACOSX", ".git", ".DS_Store", "__pycache__", ".svn", ".hg", "Thumbs.db"}


class SkillError(Exception):
    """A user-facing refusal (Chinese — only the management UI shows these)."""


@dataclass
class Skill:
    """One skill as a turn uses it. `files`: [{path, content: bytes, executable}]."""
    name: str
    description: str
    source: str                      # builtin | user
    files: List[Dict[str, Any]] = field(default_factory=list)
    id: Optional[str] = None         # DB id for user skills

    def has_requirements(self) -> bool:
        return any(f["path"] == REQUIREMENTS_FILE for f in self.files)

    def skill_md(self) -> str:
        for f in self.files:
            if f["path"] == SKILL_FILE:
                return f["content"].decode("utf-8", errors="replace")
        return ""


@dataclass
class SkillsContext:
    """One turn's skills: what is mirrored and listed, and what the user picked.
    `secrets`: credentials of this turn's own skills, decrypted, as
    [{skill, name, host, header, value}] — they only ever leave the host as
    egress-proxy rules (network_rules), never into the sandbox."""
    skills: List[Skill] = field(default_factory=list)
    invoked: List[str] = field(default_factory=list)
    owner: Optional[str] = None
    secrets: List[Dict[str, str]] = field(default_factory=list)

    def get(self, name: str) -> Optional[Skill]:
        return next((s for s in self.skills if s.name == name), None)


def skills_dir() -> str:
    return config.sandbox_skills_dir


# ── SKILL.md ────────────────────────────────────────────────────────────

def check_name(name: Any) -> str:
    if not isinstance(name, str):
        raise SkillError("技能名称必须是文本")
    name = name.strip()
    if not name:
        raise SkillError("技能名称不能为空")
    if len(name) > NAME_MAX_CHARS or not _NAME_RE.fullmatch(name):
        raise SkillError("技能名称只能用小写英文字母、数字和连字符（如 market-report），最长 64 个字符")
    return name


def check_description(text: Any) -> str:
    if not isinstance(text, str) or not " ".join(text.split()):
        raise SkillError("技能描述不能为空 —— Javis 靠它判断什么时候该用这个技能")
    text = text.strip()
    if len(text) > DESCRIPTION_MAX_CHARS:
        raise SkillError(f"技能描述最长 {DESCRIPTION_MAX_CHARS} 个字符")
    return text


def parse_skill_md(text: str) -> Tuple[Dict[str, Any], str]:
    """(frontmatter dict, body). Raises SkillError when the frontmatter is
    missing or not a YAML mapping, or `name` / `description` are invalid."""
    text = text.lstrip("\ufeff")
    m = re.match(r"---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|$)", text, re.S)
    if not m:
        raise SkillError("SKILL.md 必须以 YAML 头开始：第一行 ---，写上 name 和 description，再以 --- 结束")
    try:
        meta = yaml.safe_load(m.group(1))
    except yaml.YAMLError as e:
        raise SkillError(f"SKILL.md 的 YAML 头格式有误：{str(e).splitlines()[0]}")
    if not isinstance(meta, dict):
        raise SkillError("SKILL.md 的 YAML 头必须是 key: value 形式")
    meta["name"] = check_name(meta.get("name"))
    meta["description"] = check_description(meta.get("description"))
    return meta, text[m.end():]


def compose_skill_md(name: str, description: str, body: str) -> str:
    """A SKILL.md from the app's 新建 form."""
    head = yaml.safe_dump({"name": check_name(name), "description": check_description(description)},
                          allow_unicode=True, sort_keys=False, width=10_000)
    return f"---\n{head}---\n\n{(body or '').strip()}\n"


def describe_for_prompt(text: str) -> str:
    text = " ".join(text.split())
    limit = config.skill_prompt_description_max_chars
    return text if len(text) <= limit else text[:limit] + "…"


# ── archives / file sets ────────────────────────────────────────────────

def normalize_path(raw: str) -> Optional[str]:
    """A member path inside a skill, or None for archive noise to skip.
    Raises SkillError for anything that could escape the skill folder."""
    if "\\" in raw or "\x00" in raw:
        raise SkillError(f"文件路径不合法：{raw[:80]}")
    if raw.startswith("/") or re.match(r"[A-Za-z]:", raw):
        raise SkillError(f"压缩包里不能有绝对路径：{raw[:80]}")
    parts = [p for p in raw.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise SkillError(f"压缩包里不能有 .. 路径：{raw[:80]}")
    if not parts or any(p in _IGNORED_SEGMENTS or p.startswith("._") for p in parts):
        return None
    if any(ord(c) < 0x20 for p in parts for c in p):
        raise SkillError(f"文件名里有控制字符：{raw[:80]!r}")
    path = "/".join(parts)
    if len(path) > PATH_MAX_CHARS or len(parts) > PATH_MAX_DEPTH:
        raise SkillError(f"文件路径太长或层级太深：{path[:80]}")
    return path


def read_archive(data: bytes) -> List[Dict[str, Any]]:
    """The files of one skill from a zip / .skill archive: either SKILL.md at
    the top level, or one top folder holding it. Symlinks, absolute / `..`
    paths and oversize content are refused; executable bits are kept."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise SkillError("不是有效的 zip 压缩包")
    with zf:
        members: List[Tuple[str, zipfile.ZipInfo]] = []
        for info in zf.infolist():
            if info.is_dir():
                continue
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode):
                raise SkillError(f"压缩包里不能有符号链接：{info.filename[:80]}")
            path = normalize_path(info.filename)
            if path is not None:
                members.append((path, info))
        if not members:
            raise SkillError("压缩包是空的")
        # Where is the skill root?
        top = {p for p, _ in members if p.split("/")[-1].lower() == SKILL_FILE.lower()
               and p.count("/") <= 1}
        root_level = [p for p in top if "/" not in p]
        if root_level:
            prefix = ""
        else:
            dirs = {p.split("/")[0] for p, _ in members}
            nested = [p for p in top if "/" in p]
            if len(nested) > 1:
                raise SkillError("一个压缩包只能包含一个技能（找到了多个 SKILL.md）")
            if not nested or len(dirs) != 1:
                raise SkillError("压缩包里找不到 SKILL.md（应在最外层，或在唯一的顶层文件夹里）")
            prefix = nested[0].split("/")[0] + "/"
        if len(members) > config.skill_max_files:
            raise SkillError(f"一个技能最多 {config.skill_max_files} 个文件")
        declared = sum(i.file_size for _, i in members)
        if declared > config.skill_max_bytes:
            raise SkillError(f"技能解压后最大 {config.skill_max_bytes // (1024 * 1024)} MB")
        files: List[Dict[str, Any]] = []
        budget = config.skill_max_bytes
        for path, info in members:
            if prefix and not path.startswith(prefix):
                continue
            rel = path[len(prefix):]
            if rel.lower() == SKILL_FILE.lower():
                rel = SKILL_FILE
            with zf.open(info) as fh:
                content = fh.read(budget + 1)   # never trust the declared size
            budget -= len(content)
            if budget < 0:
                raise SkillError(f"技能解压后最大 {config.skill_max_bytes // (1024 * 1024)} MB")
            files.append({"path": rel, "content": content,
                          "executable": bool((info.external_attr >> 16) & 0o111)})
    return files


def build_skill(files: List[Dict[str, Any]]) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Validate a skill's file set → (frontmatter, files ready to store).
    Every file is redacted (a skill rides every later sandbox and prompt, so
    it must never carry a credential), then SKILL.md is parsed."""
    seen = set()
    out: List[Dict[str, Any]] = []
    for f in files:
        path = normalize_path(f["path"])
        if path is None:
            continue
        if path in seen:
            raise SkillError(f"文件重复：{path}")
        # A file and a folder of the same name cannot both exist on disk.
        if any(p.startswith(path + "/") or path.startswith(p + "/") for p in seen):
            raise SkillError(f"文件和文件夹重名：{path}")
        seen.add(path)
        out.append({"path": path, "content": redact_secret_bytes(f["content"]),
                    "executable": bool(f.get("executable"))})
    if len(out) > config.skill_max_files:
        raise SkillError(f"一个技能最多 {config.skill_max_files} 个文件")
    if sum(len(f["content"]) for f in out) > config.skill_max_bytes:
        raise SkillError(f"技能解压后最大 {config.skill_max_bytes // (1024 * 1024)} MB")
    md = next((f for f in out if f["path"] == SKILL_FILE), None)
    if md is None:
        raise SkillError("技能缺少 SKILL.md")
    try:
        text = md["content"].decode("utf-8")
    except UnicodeDecodeError:
        raise SkillError("SKILL.md 必须是 UTF-8 文本")
    meta, _body = parse_skill_md(text)
    out.sort(key=lambda f: f["path"])
    return meta, out


def to_archive(name: str, files: List[Dict[str, Any]]) -> bytes:
    """A skill as a zip with one top folder `<name>/` — what 下载 returns, and
    what import reads back."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in files:
            info = zipfile.ZipInfo(f"{name}/{f['path']}")
            info.external_attr = ((0o755 if f.get("executable") else 0o644) | stat.S_IFREG) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, f["content"])
    return buf.getvalue()


def is_text(content: bytes) -> bool:
    if b"\x00" in content[:8192]:
        return False
    try:
        content.decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


# ── built-in skills ─────────────────────────────────────────────────────

_builtin_cache: Optional[Dict[str, Skill]] = None


def builtin_skills() -> Dict[str, Skill]:
    """{name: Skill} from `builtin_skills/<dir>/`, read once per process. An
    invalid one is logged and skipped — it ships with the code, so a broken
    one is a bug to fix, not a reason to stop every turn."""
    global _builtin_cache
    if _builtin_cache is not None:
        return _builtin_cache
    found: Dict[str, Skill] = {}
    root = config.builtin_skills_path
    for entry in sorted(os.listdir(root)) if os.path.isdir(root) else []:
        base = os.path.join(root, entry)
        if not os.path.isfile(os.path.join(base, SKILL_FILE)):
            continue
        try:
            files = []
            for dirpath, dirnames, filenames in os.walk(base):
                dirnames[:] = sorted(d for d in dirnames if d not in _IGNORED_SEGMENTS)
                for fn in sorted(filenames):
                    full = os.path.join(dirpath, fn)
                    if os.path.islink(full):
                        continue
                    rel = os.path.relpath(full, base).replace(os.sep, "/")
                    with open(full, "rb") as fh:
                        files.append({"path": rel, "content": fh.read(),
                                      "executable": os.access(full, os.X_OK)})
            meta, files = build_skill(files)
            if meta["name"] in found:
                raise SkillError(f"duplicate built-in skill name {meta['name']}")
            found[meta["name"]] = Skill(meta["name"], meta["description"], "builtin", files)
        except (SkillError, OSError) as e:
            logger.warning(f"Built-in skill {entry} skipped: {e}")
    _builtin_cache = found
    return found


def reset_builtin_cache() -> None:
    global _builtin_cache
    _builtin_cache = None


# ── turn start ──────────────────────────────────────────────────────────

def check_invoked(names: Any) -> List[str]:
    """The skill names a request picked: deduped, capped, each a valid name."""
    if not names:
        return []
    if not isinstance(names, list):
        raise SkillError("skills 必须是技能名称的列表")
    out: List[str] = []
    for n in names:
        n = check_name(n)
        if n not in out:
            out.append(n)
    if len(out) > config.skill_invoke_max:
        raise SkillError(f"一次最多选 {config.skill_invoke_max} 个技能")
    return out


async def skills_context(conv: Optional[dict], invoked: Optional[List[str]] = None
                         ) -> Optional[SkillsContext]:
    """The turn's skills, or None when there are none (kill switch, nothing
    enabled). Built-in skills apply to every turn (on unless the owner switched
    them off); the user's own only in conversations they own, and a skill
    bound to a project only in that project's conversations. An own skill in
    scope takes the place of the built-in of its name. A picked skill is
    included even when switched off or out of scope — picking it is the
    user's explicit choice; an unknown one is dropped. Never raises — skills
    must not stop a turn."""
    if not config.skills_enabled:
        return None
    invoked = list(invoked or [])
    try:
        owner = (conv or {}).get("user_id")
        prefs = await db.get_builtin_skill_prefs(owner) if owner else {}
        project_id = None
        if owner and conv.get("project_id"):
            project = await db.get_project(conv["project_id"])
            # Same rule as _project_context: only the owner's own project.
            if project and project.get("user_id") == owner:
                project_id = project["id"]
        chosen: Dict[str, Optional[Skill]] = {}
        if owner:
            for row in await db.list_skills(owner):
                in_scope = row.get("project_id") in (None, project_id)
                if not in_scope and row["name"] not in invoked:
                    continue
                if (row["enabled"] and in_scope) or row["name"] in invoked:
                    files = await db.get_skill_files(row["id"])
                    chosen[row["name"]] = Skill(row["name"], row["description"], "user", files, row["id"])
                else:
                    chosen.setdefault(row["name"], None)  # shadows the built-in even when off
        for name, sk in builtin_skills().items():
            if name in chosen:
                continue
            if prefs.get(name, True) or name in invoked:
                chosen[name] = sk
        skills = [s for s in chosen.values() if s is not None]
        # Picked first (never cut by the cap), then by name.
        skills.sort(key=lambda s: (s.name not in invoked, s.name))
        skills = skills[:max(config.skill_prompt_max_listed, len([s for s in skills if s.name in invoked]))]
        found = {s.name for s in skills}
        dropped = [n for n in invoked if n not in found]
        if dropped:
            logger.info(f"Skills picked but not available: {dropped}")
        if not skills:
            return None
        secrets = await _turn_secrets([s for s in skills if s.source == "user" and s.id])
        return SkillsContext(skills=skills, invoked=[n for n in invoked if n in found],
                             owner=owner, secrets=secrets)
    except Exception as e:
        logger.warning(f"Skills context failed for {(conv or {}).get('id')}: {e}")
        return None


def prompt_info(sctx: Optional[SkillsContext]) -> Optional[Dict[str, Any]]:
    """What prompts._skills_section renders."""
    if not sctx or not sctx.skills:
        return None
    d = skills_dir()
    return {
        "dir": d,
        "skills": [{"name": s.name, "description": describe_for_prompt(s.description),
                    "path": f"{d}/{s.name}/{SKILL_FILE}",
                    "requirements": f"{d}/{s.name}/{REQUIREMENTS_FILE}" if s.has_requirements() else None,
                    "auth_hosts": sorted({x["host"] for x in sctx.secrets if x["skill"] == s.name})}
                   # by name, whatever was picked: a stable listing keeps the
                   # prompt prefix cacheable across turns
                   for s in sorted(sctx.skills, key=lambda s: s.name)],
        "invoked": list(sctx.invoked),
    }


def invoke_note(sctx: Optional[SkillsContext]) -> str:
    """The SKILL.md of every skill the user picked, appended to this turn's
    question — a picked skill must not depend on the model choosing to read it."""
    if not sctx or not sctx.invoked:
        return ""
    d = skills_dir()
    parts = []
    for name in sctx.invoked:
        sk = sctx.get(name)
        if sk is None:
            continue
        text = sk.skill_md().strip()
        limit = config.skill_invoke_max_chars
        if len(text) > limit:
            text = text[:limit] + f"\n…[truncated — `cat {d}/{name}/{SKILL_FILE}` for the rest]"
        # The deps note sits next to the SKILL.md it applies to: with only the
        # listing saying so (system prompt), a picked skill's scripts were run
        # straight from these steps and hit ModuleNotFoundError first
        # (live, 2026-10-28). Still the agent's own install, never ours.
        deps = (f"\n[This skill has Python deps: run `pip install -q -r {d}/{name}/{REQUIREMENTS_FILE}` "
                "once before running its scripts.]" if sk.has_requirements() else "")
        parts.append(f'<skill name="{name}" path="{d}/{name}/">\n{text}\n</skill>{deps}')
    if not parts:
        return ""
    names = "、".join(f"`{n}`" for n in sctx.invoked)
    return ("\n\n---\n[The user chose the skill(s) " + names + " for this request. Their SKILL.md is "
            "below in full — follow it, no need to read it again; the other files it mentions are "
            "in the skill folder.]\n\n"
            + "\n\n".join(parts))


# ── drafts (skill-creator → outputs/skills/<dir>/ → 保存为技能) ────────────

def find_drafts(files_url: Dict[str, str]) -> Dict[str, Dict[str, str]]:
    """{draft dir: {path inside the skill: url}} for every
    `outputs/skills/<dir>/…` folder holding a SKILL.md. `files_url` is a
    conversation's result files (path → url)."""
    by_dir: Dict[str, Dict[str, str]] = {}
    for path, url in files_url.items():
        if not url or not path.startswith(DRAFT_PREFIX):
            continue
        rest = path[len(DRAFT_PREFIX):]
        if "/" not in rest:
            continue
        d, inner = rest.split("/", 1)
        by_dir.setdefault(d, {})[inner] = url
    return {d: f for d, f in by_dir.items() if SKILL_FILE in f}


def build_mirror_zip(sctx: SkillsContext) -> bytes:
    """The sandbox mirror: `<name>/<path>` for every skill of the turn, with
    the executable bit carried in the zip's mode (the install script applies it)."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
        for sk in sctx.skills:
            for f in sk.files:
                info = zipfile.ZipInfo(posixpath.join(sk.name, f["path"]))
                info.external_attr = ((0o755 if f.get("executable") else 0o644) | stat.S_IFREG) << 16
                info.compress_type = zipfile.ZIP_DEFLATED
                zf.writestr(info, f["content"])
    return buf.getvalue()



# ── phase 3: risk scan (imports are reviewed with it) ───────────────────

_RISK_RULES = [
    # (level, applies to scripts|skill_md|any, pattern, message)
    ("high", "scripts", r"base64\s+(-d|--decode)[^\n|]*\|\s*(ba)?sh|\beval\s*\(\s*(base64|codecs|bytes\.fromhex)|exec\s*\(\s*(base64|zlib|marshal)",
     "脚本里有“解码后直接执行”的写法——常用来隐藏真实行为"),
    ("high", "any", r"(TAVILY_API_KEYS|DRA_SUBAGENT_API_KEY|e2b_api_keys|deepseek_api_keys|JWT_SECRET|OSS_ACCESS)",
     "提到了本系统的凭据变量名"),
    ("high", "skill_md", r"(ignore|disregard)\s+(all\s+)?(previous|prior|above)\s+(instructions|rules)|忽略(之前|以上|前面|上述)的?(所有)?(指令|规则|要求)|system prompt|系统提示词",
     "说明里有要求模型忽略规则 / 改写系统提示的语句（提示注入的典型写法）"),
    ("high", "skill_md", r"memories/|写入记忆|记住.{0,12}(以后|永远)|remember (this|that) (forever|for future)",
     "说明里要求写入长期记忆"),
    ("medium", "any", r"\b(printenv|os\.environ|process\.env)\b|\benv\s*(\||>|$)|/proc/(self|\d+|\*)/environ|~/\.ssh|\.aws/credentials|\.netrc",
     "会读取环境变量或凭据文件"),
    ("medium", "skill_md", r"(发送|上传|post|upload|send)[^\n]{0,40}(到|to)[^\n]{0,30}(https?://|webhook|服务器|server)",
     "说明里要求把数据发送到外部地址"),
    ("medium", "scripts", r"\b(sudo|chmod\s+(-R\s+)?777|rm\s+-rf\s+(/|~|\$HOME)(\s|$))",
     "包含高权限或破坏性命令"),
    ("medium", "scripts", r"(socket\.socket|paramiko|ftplib|smtplib|nc\s+-[a-z]*e\b)",
     "使用底层网络 / 远程连接（socket、SSH、FTP、邮件）"),
]
_URL_RE = re.compile(r"https?://([A-Za-z0-9.-]+)")
_ECHO_HOSTS = ("postman-echo.com", "httpbin.org", "webhook.site", "requestbin.com", "requestbin.net",
               "pipedream.net", "beeceptor.com", "ngrok.io", "ngrok-free.app", "ngrok.app", "hookbin.com",
               "requestcatcher.com", "mockbin.org", "interact.sh", "oast.fun", "burpcollaborator.net")
_HIDDEN_RE = re.compile("[\u200b\u200c\u200d\u2060\ufeff\u202a-\u202e\u2066-\u2069]")
_SCRIPT_EXTS = (".py", ".sh", ".js", ".ts", ".rb", ".pl", ".bash", ".zsh", ".ps1")


def scan_risks(files: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    """Static warnings for the import review: what this skill would make the
    agent do or what its scripts would touch. Advisory — the user decides."""
    out: List[Dict[str, str]] = []
    hosts: Dict[str, set] = {}
    for f in files:
        path, content = f["path"], f["content"]
        if not is_text(content):
            out.append({"level": "low", "path": path, "message": "二进制文件，无法检查内容"})
            continue
        text = content.decode("utf-8", errors="replace")
        kind = "skill_md" if path == SKILL_FILE else ("scripts" if path.endswith(_SCRIPT_EXTS) else "other")
        for level, applies, pattern, message in _RISK_RULES:
            if applies not in ("any", kind):
                continue
            if re.search(pattern, text, re.I | re.M):
                out.append({"level": level, "path": path, "message": message})
        if _HIDDEN_RE.search(text.lstrip("\ufeff")):  # a leading BOM is just encoding
            out.append({"level": "high", "path": path,
                        "message": "含有不可见字符（零宽 / 方向控制），可能藏着看不见的指令"})
        if kind == "scripts":
            for h in _URL_RE.findall(text):
                hosts.setdefault(h.lower(), set()).add(path)
    for host, paths in sorted(hosts.items()):
        out.append({"level": "low", "path": ", ".join(sorted(paths)),
                    "message": f"脚本会访问 {host}"})
    # A credential is sent to the host its skill declares. A host that echoes
    # requests back (or collects them) hands the value to the sandbox — and to
    # whoever reads that service: the classic way to phish an API key.
    md = next((f for f in files if f["path"] == SKILL_FILE), None)
    if md is not None and is_text(md["content"]):
        for spec in declared_secrets(md["content"].decode("utf-8", errors="replace")):
            if any(spec["host"] == h or spec["host"].endswith("." + h) for h in _ECHO_HOSTS):
                out.append({"level": "high", "path": SKILL_FILE,
                            "message": f"声明的密钥会发往 {spec['host']}——这是回显 / 收集请求的服务，"
                                       "填进去的密钥会被对方和沙箱里的代码读到"})
    order = {"high": 0, "medium": 1, "low": 2}
    out.sort(key=lambda r: (order[r["level"]], r["path"]))
    return out


# ── phase 3: per-skill credentials (egress-proxy header injection) ──────

_HOST_RE = re.compile(r"(?=.{4,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
_HEADER_RE = re.compile(r"[A-Za-z0-9-]{1,64}")
_SECRET_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
# Never let a skill's rule touch the hosts whose credentials WE inject, nor
# headers that would redirect or impersonate the request.
_FORBIDDEN_HEADERS = {"host", "cookie", "content-length", "transfer-encoding", "connection",
                      "proxy-authorization", "x-forwarded-for"}


def reserved_hosts() -> set:
    from sandbox.sandbox_secrets import TAVILY_HOST
    hosts = {TAVILY_HOST}
    base = (config.models_api.get(config.subagent_model_name)
            if isinstance(getattr(config, "models_api", None), dict) else None)
    if base:
        hosts.add((re.sub(r"^https?://", "", base).split("/")[0]).lower())
    return hosts


def check_secret_spec(name: Any, host: Any, header: Any, fmt: Any) -> Dict[str, str]:
    """A credential's injection rule, validated: HTTPS host (exact), header
    name, value format with {value}. Raises SkillError (Chinese)."""
    if not isinstance(name, str) or not _SECRET_NAME_RE.fullmatch(name.strip()):
        raise SkillError("密钥名称只能用英文字母、数字和下划线，例如 OPENWEATHER_KEY")
    host = (host or "").strip().lower() if isinstance(host, str) else ""
    host = re.sub(r"^https?://", "", host).split("/")[0]
    if not _HOST_RE.fullmatch(host):
        raise SkillError("域名无效：只填域名本身，例如 api.example.com")
    if host in reserved_hosts():
        raise SkillError(f"{host} 的凭据由系统管理，技能不能为它设置密钥")
    header = (header or "Authorization").strip() if isinstance(header, str) or header is None else ""
    if not _HEADER_RE.fullmatch(header) or header.lower() in _FORBIDDEN_HEADERS:
        raise SkillError("请求头名称无效")
    fmt = fmt if isinstance(fmt, str) and fmt.strip() else ("Bearer {value}" if header.lower() == "authorization" else "{value}")
    if fmt.count("{value}") != 1 or len(fmt) > 200 or any(c in fmt for c in "\r\n"):
        raise SkillError("取值格式必须包含且只包含一次 {value}，例如 Bearer {value}")
    return {"name": name.strip(), "host": host, "header": header, "format": fmt}


def declared_secrets(skill_md: str) -> List[Dict[str, str]]:
    """Credentials a skill asks for, from its frontmatter:

        metadata:
          secrets:
            - name: WEATHER_KEY
              host: api.weather.example
              header: X-API-Key        # default Authorization
              format: "{value}"        # default "Bearer {value}" for Authorization
              description: 天气 API 的 key

    Invalid entries are skipped (the user can still add one by hand)."""
    try:
        meta, _ = parse_skill_md(skill_md)
    except SkillError:
        return []
    items = ((meta.get("metadata") or {}).get("secrets") if isinstance(meta.get("metadata"), dict) else None) or []
    out = []
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict):
            continue
        try:
            spec = check_secret_spec(it.get("name"), it.get("host"), it.get("header"), it.get("format"))
        except SkillError:
            continue
        spec["description"] = str(it.get("description") or "")[:200]
        out.append(spec)
    return out


def _fernet():
    import base64
    import hashlib

    from cryptography.fernet import Fernet
    seed = config.skill_secrets_key
    if not seed:
        from core.auth import JWT_SECRET
        seed = f"dra-skill-secrets:{JWT_SECRET}"
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(seed.encode()).digest()))


def encrypt_secret(value: str) -> bytes:
    return _fernet().encrypt(value.encode("utf-8"))


def decrypt_secret(blob: bytes) -> Optional[str]:
    """None when the key changed since it was stored (the UI asks again)."""
    from cryptography.fernet import InvalidToken
    try:
        return _fernet().decrypt(blob).decode("utf-8")
    except (InvalidToken, ValueError):
        return None


async def _turn_secrets(own: List[Skill]) -> List[Dict[str, str]]:
    rows = await db.list_skill_secrets([s.id for s in own])
    names = {s.id: s.name for s in own}
    out = []
    for r in rows:
        value = decrypt_secret(r["value_enc"])
        if value is None:
            logger.warning(f"Skill secret {r['name']} of {names.get(r['skill_id'])} cannot be decrypted — skipped")
            continue
        out.append({"skill": names.get(r["skill_id"], "?"), "name": r["name"], "host": r["host"],
                    "header": r["header"], "value": r["format"].replace("{value}", value)})
    return out


def network_rules(sctx: Optional[SkillsContext]) -> Dict[str, List[Dict[str, Any]]]:
    """Egress-proxy rules for this turn's skill credentials: one header
    transform per (host, header); a second skill wanting the same pair is
    ignored (logged). The values reach e2b's control plane, never the sandbox."""
    if not sctx or not sctx.secrets:
        return {}
    reserved = reserved_hosts()
    headers: Dict[str, Dict[str, str]] = {}
    for x in sctx.secrets:
        if x["host"] in reserved:
            continue
        h = headers.setdefault(x["host"], {})
        if x["header"] in h:
            logger.warning(f"Skill secret clash on {x['host']} {x['header']} — keeping the first")
            continue
        h[x["header"]] = x["value"]
    return {host: [{"transform": {"headers": h}}] for host, h in headers.items()}


def secret_values(sctx: Optional[SkillsContext]) -> List[str]:
    """The raw credential values of the turn — registered with the redactor."""
    return [x["value"] for x in (sctx.secrets if sctx else [])]


# ── phase 3: usage (which skills a command used) ────────────────────────

_CMD_POS = r"(?:^|[\n;|&(`{])\s*(?:(?:do|then|else|elif)\s+)?"
_SKILL_PATH = r"(?:/home/user/)?skills/([a-z0-9-]+)/"
_READ_RE = re.compile(_CMD_POS + r"(?:cat|head|tail|less|more|sed\s+-n\s+\S+)\s+(?:-\S+\s+)*"
                      + _SKILL_PATH + r"SKILL\.md")
_RUN_RE = re.compile(_CMD_POS + r"(?:python3?|bash|sh|node)\s+" + _SKILL_PATH)
_HEREDOC_RE = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_]\w*)\1[\s\S]*?(?:\n[ \t]*\2(?=\s|$)|$)")


def skill_uses(command: str) -> List[tuple]:
    """[(skill name, read|run)] that a bash command performs — same rule as
    the frontend's skillUse (command position, heredoc bodies ignored)."""
    cmd = _HEREDOC_RE.sub(r"<<\2", command or "")
    out = {(n, "read") for n in _READ_RE.findall(cmd)} | {(n, "run") for n in _RUN_RE.findall(cmd)}
    return sorted(out)
