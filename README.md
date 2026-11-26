# Javis

[English](README.en.md) · 中文

**一个常开的个人智能体。** 交代一次，它记着、盯着、在后台做，有结果了回来找你。不用同时开好几个会话、记着哪个在干什么：你只对它说话，派活、等待、什么时候开口由它来管。自己部署，Apache-2.0。

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/home-dark.png">
  <img alt="Javis 主页：一天的天色；主线里任务做完、盯梢触发，它自己回来" src="docs/images/home-light.png">
</picture>

> **早期版本（0.1），界面只有中文。** 作者每天在一台 macOS 机器上使用。Linux 只在 Ubuntu 24.04（arm64，嵌套 Docker）上完整跑过一遍；x86 Linux 和服务器部署（nginx + systemd）没有实测。接口和数据结构可能会变。

## 一天里的 Javis

下面是演示账号里真实跑过的一段，截图就来自它：

1. **交代。** "北京气温一低于 4.5 度就告诉我。""查一下北京租房签合同前要核对什么，做成一页能打印的清单，放后台做。"
2. **它去做，对话不占着。** 清单交给一个后台任务，气温由后端每十分钟看一次；没破线之前不调用模型。
3. **它回来找你。** 任务做完、气温破线、提醒到点，都会自己开始一轮，需要你知道的才发通知。
4. **你教它分寸。** 每条通知可以评"有用 / 不必打扰"，说一句"以后回我短一点"，它会写进自己的记忆，你随时能看、能改。

![演示的四十分钟：三条消息之后，提醒、任务完成、条件成立各自开启一轮](docs/images/timeline.png)

## 能做什么

| | | 依赖 |
|---|---|---|
| **主线** | 一条不结束的对话，消息、提醒、任务结果、盯梢都汇到这里。 | |
| **提醒与跟进** | "两分钟后提醒我喝水"，到点它自己回来。每天、每周这类周期任务只会**提议**一张卡片，你确认才生效。 | |
| **后台任务** | 调研、报告、分析交给独立的任务，有自己的工作区。随时点进去看过程、插话、接着做；被打断了能接着干。 | |
| **盯梢** | 定时看网页、接口或 RSS，越线、变化、有新条目才叫它。 | |
| **通知** | 网页提示和系统推送，关掉标签页也能收到。 | 推送要 HTTPS 或本机地址 |
| **记忆** | 一组你能直接编辑的 Markdown 文件，每次改动都能撤销。 | |
| **技能与连接器** | `SKILL.md` 技能；MCP 连接器（支持 OAuth 登录）。 | 各连接器的账号 |
| **沙箱里动手** | 跑命令、写代码、搜网页、看图、派子代理。 | Docker 或 e2b |
| **虚拟桌面** | 开一台云端桌面操作网页，你可以旁观、接管、替它扫码登录。 | **e2b key** |

![后台的通知页：每条通知可以评"有用 / 不必打扰"](docs/images/console.png)

## 先知道这几件事

- **"常开"的前提是机器开着、后端在跑。** 关机或睡眠时什么都不会触发。错过的提醒和定时任务，6 小时内开机会补一次，**再晚就跳过，一次性提醒也一样**（只在定时任务里留一条"已错过"）。真要常开，请放在不关机的机器上。
- **它只对交代过的事作出反应。** 能让它行动的只有四样：你的消息、定时、任务的进展、盯梢。它不会自己去翻你的日历和邮箱，也没有信息流推荐。
- **存储在你的机器上，但内容会发出去。** 对话、图片、相关的记忆和文件内容会发给你配置的模型接口；搜索词和要读的网址发给 Tavily；虚拟桌面和 e2b 沙箱在 e2b 的云上；连接器的内容发给对应的服务；推送通知加密后经浏览器厂商转发。
- **费用由你的 key 承担，没有花费上限。** 作者一个人 11 月 20 日至 26 日的用量里，**64% 的 token 花在没有人打字的轮次和后台任务上**。中位数：打字的一轮约 12 万 token，事件触发的一轮约 23 万，一个后台任务约 200 万、最高近 700 万；输入里约四分之三命中缓存。样本很小，只当量级看。目前只限数量（同时 3 个任务、20 个盯梢）。**请先在模型供应商那里设好额度**，账户页的"用量"会按来源列出。
- **一个部署只有一个主人。** 可以邀请别人注册，但 Javis 主线只属于第一个账号。

## 快速开始

需要 Python 3.11+、Node.js 22.12+、Docker，以及一个**支持图片输入和工具调用**的模型（纯文本模型不能用）和 [Tavily](https://tavily.com) 的 key。

```bash
git clone https://github.com/Paul33333/JAVIS-Agent javis && cd javis
bash setup.sh             # 创建 .env、装依赖、构建沙箱镜像（约 1.8 GB，第一次要几分钟）
# 编辑 .env，填下面两项
bash start.sh             # 后端 :6333，前端 :7333
```

```dotenv
# 模型 ①：DeepSeek（默认）
deepseek_api_keys=sk-...

# 模型 ②：任何 OpenAI 兼容接口
# DRA_MODEL_PROFILE=openai
# DRA_MODEL_BASE_URL=https://api.example.com/v1
# DRA_MODEL_API_KEY=...
# DRA_MODEL_NAME=...

# 联网搜索
TAVILY_API_KEYS=tvly-...

# 可选：虚拟桌面（https://e2b.dev）
# e2b_api_keys=e2b_...
```

`start.sh` 最后会打印一个带初始化码的注册链接，用它注册：**第一个注册的账号就是主人**，之后注册需要邀请码。之后打开 <http://localhost:7333> 即可。`bash status.sh` 看状态，`bash stop.sh` 停止。

没有激活 virtualenv / conda 时，Python 依赖装在本目录的 `.venv`。其余配置都有默认值，见 [`.env.example`](.env.example)；模型写法见 [models.md](docs/architecture/models.md)；Docker 的问题见 [local-docker.md](docs/local-docker.md)。

### 装好后的五分钟

1. **开通知：** 后台 → 通知 → 开启。
2. **试提醒：** "两分钟后提醒我喝水"，然后关掉标签页。
3. **试盯梢：** "北京气温低于 5 度就告诉我，用 open-meteo 的接口。"
4. **试后台任务：** "查一下……，做成一页 HTML，放后台做，做好叫我。"
5. **定人设：** 记忆 → `javis-persona.md`，改成你想要的称呼和脾气。

## 数据、备份、升级

运行数据都在 `data/` 里（`JAVIS_DATA_DIR` 可改），不进 git；配置是仓库里的 `.env`，日志在 `logs/`。

| 内容 | 位置（`data/` 下） |
|---|---|
| 对话、记忆、任务、技能、连接器 | `conversations.db`（运行时还有 `-wal`、`-shm`） |
| 推送密钥 | `javis_vapid.pem` |
| 工作区和结果文件 | `workspaces/`、`files/` |
| 上传、项目文件、图片预览 | `uploads/`、`project_files/`、`previews/` |
| 浏览器登录状态（开了虚拟桌面时） | `desktop_profiles/` |

**备份：** `bash stop.sh` 之后复制 `data/` 和 `.env`。它们含密钥、登录状态和你的全部对话，按机密保管。

**升级：**

```bash
bash stop.sh && git pull && bash setup.sh && bash start.sh
```

数据库启动时自动迁移，升级前先备份。`docker/sandbox/` 有改动时再跑一次 `bash scripts/build_docker_sandbox.sh`。

## 安全边界

Javis 会在沙箱里执行模型写的命令，也会读外部网页。

**由代码强制的：**
- 主线里没有人打字的轮次（提醒、定时、盯梢、任务结果）以及它们开的任务，需要登录的连接器只能用只读工具。
- 周期任务必须由你在卡片上确认。
- 连接器和技能的凭据在沙箱外注入，不进沙箱。
- 沙箱输出会抹掉已知密钥；模型生成的 HTML 隔离运行；盯梢不能访问私有网段。

**只靠模型判断的：**
- **你打字发起的轮次，以及它开的后台任务，有连接器的全部权限。** 发送、发布、花钱没有强制确认。
- **不进主线的定时任务**（在独立对话里跑），对你为它勾选的连接器也有全部权限；默认一个都不勾。
- 沙箱能联网；不需要登录的连接器不受只读限制。
- 提示注入无法完全避免：它读到的网页可能想指使它。**不要把承受不起后果的权限交给连接器。**

**部署时注意：**
- **Docker 沙箱只适合单人自用的机器。** 隔离只有容器这一层，容器能访问本机 `127.0.0.1` 上的服务，模型和 Tavily 的 key 可能以环境变量进容器。不要用它对外开放注册。
- 默认只监听本机。要从其他设备访问，放到 HTTPS 反向代理后面（[`nginx.conf.example`](nginx.conf.example)），不要暴露前端开发服务器。
- Linux + Docker 默认配置下，没有人打字的轮次用不了需要登录的连接器，见 [local-docker.md](docs/local-docker.md)。

报告漏洞见 [SECURITY.md](SECURITY.md)，完整规则见 [security.md](docs/architecture/security.md)。

## 它怎么工作

![架构：你打字直接开一轮；定时器、盯梢、任务结束先进收件箱，由 worker 整批领取；结果以通知回到你；宿主可信，沙箱不可信](docs/images/architecture.png)

- **薄骨架、普通工具。** 宿主只提供事件簿、一个 worker 和通知；其余能力都是模型自己选择调用的 `dra-*` 命令，不往每一轮里强塞流程。
- **说明按需展开。** 主循环只有执行命令和编辑文件两个工具；连接器的工具不注册成模型工具，提示词里每个连接器只占一行，用到时再用 `dra-mcp tools` / `schema` 逐层查看。工具列表从不变化，前缀缓存不会因为接了一个服务就失效。用不了的连接器会写明原因，不会悄悄消失。
- **默认安静。** 没有人打字的轮次，只有它主动调用 `dra-notify` 你才会知道；拿不准就不发。
- **权限跟着发起者走。** 你打字的轮次能用连接器的全部工具；主线里由提醒、定时、盯梢、任务结果开的轮次，需要登录的连接器只能用只读工具。由宿主判定，不听模型的说法。
- **管家不做长活。** 主线负责听和判断，长活交给任务，所以你随时能跟它说话。

技术栈：React + Vite、FastAPI + SQLite、Docker 或 e2b。设计笔记是英文的，从这几份开始：[javis.md](docs/architecture/javis.md)（怎么工作）、[javis-decisions.md](docs/architecture/javis-decisions.md)（为什么）、[key-files.md](docs/architecture/key-files.md)（代码在哪）、[deployment.md](docs/architecture/deployment.md)（生产部署）。全部索引在 [`CLAUDE.md`](CLAUDE.md)，它也供编程智能体使用。

## 参与

欢迎 issue 和 PR，先看 [CONTRIBUTING.md](CONTRIBUTING.md)。作者只在 macOS 和 arm64 Linux 上跑过，x86 Linux 和服务器部署（nginx + systemd）的实测报告尤其有用；英文界面也欢迎一起做。

Javis 从作者的另一个项目 DeepResearchAgent（研究工作站）重建而来，所以命令叫 `dra-*`，环境变量多以 `DRA_` 开头，主接口仍叫 `/DeepResearchAgent`。

## 设计文章与致谢

设计的来龙去脉写在[《Javis：一个常驻个人智能体的设计》](https://github.com/Paul33333/tinymind-blog/blob/main/content/blog/javis-%E4%B8%80%E4%B8%AA%E5%B8%B8%E9%A9%BB%E4%B8%AA%E4%BA%BA%E6%99%BA%E8%83%BD%E4%BD%93%E7%9A%84%E8%AE%BE%E8%AE%A1.md)里。两篇公开文章对它影响最大：Anthropic 的 [Building always-on agents](https://claude.com/resources/articles/building-always-on-agents)，和 DeepSeek Harness 团队的 [Super-agent 设计探索](https://mp.weixin.qq.com/s/zoS7GlReWPhfCjENGxXCdg)。

## 许可证

[Apache-2.0](LICENSE)。第三方字体和图标的许可见 [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md)。
