# Contributing / 参与

Issues and pull requests are welcome in English or Chinese. 中英文都可以。

## Before you start / 动手之前

- **A larger change: open an issue first.** / 较大的改动请先开 issue 说一声。
- **Read the subsystem's note first.** [`CLAUDE.md`](CLAUDE.md) lists the notes in `docs/architecture/` and the invariants that must not regress. If behaviour changes, update the note in the same pull request. / 改哪个模块先读它的笔记，行为变了就同步改笔记。
- **The rule of the house is a thin spine and ordinary tools.** A feature forced on every turn is unlikely to be accepted; a command the model may choose to call is. / 往每一轮里强塞的流程一般不会接受。

## Set up / 环境

```bash
bash setup.sh                                    # .env, Python deps (.venv), npm, sandbox image
.venv/bin/pip install -r requirements-dev.txt    # or your active environment
```

Python 3.11+, Node.js 22.12+. No key is needed for the tests: they mock the model, e2b, Tavily and OSS.

## Checks / 检查

```bash
python -m pytest -q                              # backend
DRA_MODEL_PROFILE=openai python -m pytest -q     # the other model profile
ruff check                                       # pyflakes rules (ruff.toml)
cd frontend && npm test && npm run build         # vitest, tsc, vite
```

CI runs the same on Python 3.11 and 3.13. / CI 会在 3.11 和 3.13 上跑同样的检查。

- A fix comes with a test that fails without it. / 修 bug 请带一个修之前会失败的测试。
- A test that needs a database sets `db.DB_PATH` and calls `init_db()`; the default one cannot be opened, so that no test ever reaches yours. / 测试不会碰到你的真实数据库。
- Colours are roles, written once (`docs/architecture/design.md`); `src/design.test.ts` enforces it.
- Python dependencies are locked: `bash scripts/update_constraints.sh <package>`, then run the suite in a fresh virtualenv.
- Never put a secret into the frontend: whatever Vite inlines is public.

## Commits and pull requests / 提交

- One subject per pull request; say what changes for the user and how you checked it. / 一个 PR 一件事，写清楚对用户有什么变化、怎么验证的。
- Do not commit `.env`, databases, workspaces or screenshots with personal data. / 不要提交 `.env`、数据库、工作区和带个人信息的截图。
- Contributions are under [Apache-2.0](LICENSE) (section 5 of the license). / 贡献按 Apache-2.0 授权。

Security problems: [SECURITY.md](SECURITY.md), not a public issue. / 安全问题请走 SECURITY.md。
