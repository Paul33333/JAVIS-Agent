# 本机 Docker 沙箱：安装与启动

`.env.example` 默认就是这个模式（`DRA_SANDBOX_BACKEND=docker`）：Agent 执行的命令在**本机的 Docker 容器**里跑，不用 e2b 云端沙箱。（`.env` 里完全没有这一项时，代码按 e2b 处理。）每轮对话起一个容器，对话的工作区就是本机目录 `data/workspaces/<对话id>/`（挂载为容器里的 `/home/user`），不做快照、不上传 OSS。启动更快（一轮准备约 1 秒，e2b 要 4–6 秒），而且不需要 e2b 账号。

**只适合单人自用的机器。** 隔离只有容器这一层：容器里能访问本机 `127.0.0.1` 上的服务（Docker Desktop 通过 `host.docker.internal` 转发），Tavily / 模型的 key 以环境变量形式进入容器（输出照常脱敏）。开放注册的线上部署不要用这个模式，继续用 e2b。

## 1. 安装 Docker

装任意一种 Docker 引擎，并保持运行：

- macOS：Docker Desktop、OrbStack 或 colima
- Linux：Docker Engine。2026-11-25 在 Ubuntu 24.04（arm64，嵌套 Docker）上实测：安装、uid 映射、只读挂载、子代理、后台任务、凭据代理都正常；x86 未测。当前用户要能用 docker 命令（加入 `docker` 组）。**无人值守的轮次用不了带凭据的连接器**：容器连不到只监听本机的后端（MCP 中继）。需要的话，让后端监听一个容器能到、外网到不了的地址，并设 `JAVIS_MCP_RELAY_BASE`

`docker` 命令不在 PATH 上也没关系：脚本和后端都会去 Docker Desktop 的默认安装位置找。实在找不到时，在 `.env` 里设置 `DRA_DOCKER_BIN=/path/to/docker`。

## 2. 配置 `.env`

`.env.example` 默认就是 docker 后端，填好模型和 Tavily 的 key 即可。`e2b_api_keys` 可以留空：只有电脑操作（虚拟桌面）还用 e2b，不填就自动关闭这项功能。

可选项（都有默认值）：

| 变量 | 默认 | 作用 |
|------|------|------|
| `DRA_WORKSPACE_DIR` | `./data/workspaces` | 各对话工作区所在的目录 |
| `DRA_DOCKER_IMAGE` | `dra-sandbox:local` | 沙箱镜像名 |
| `DRA_DOCKER_MEMORY` / `DRA_DOCKER_CPUS` | 不限 | 每个容器的内存 / CPU 上限，如 `4g` / `2` |
| `DRA_DOCKER_PIDS_LIMIT` | `4096` | 每个容器的进程数上限（防 fork 炸弹拖垮 Docker）；`0` 为不限 |
| `DRA_DOCKER_BIN` | 自动查找 | `docker` 命令路径 |

## 3. 安装与启动

```bash
bash setup.sh      # 安装依赖；Docker 模式下会检查 Docker，并在没有镜像时构建沙箱镜像
bash start.sh      # 启动；Docker 没运行或镜像不存在时会给出警告（不阻止启动）
```

沙箱镜像约 1.8 GB（Debian + Python 3.12 + Node + 预装的 Python 包 + 中文字体），第一次构建要几分钟。也可以单独构建或检查：

```bash
bash scripts/build_docker_sandbox.sh           # 构建 / 重建镜像
bash scripts/build_docker_sandbox.sh --check   # 只检查：Docker 是否在运行、镜像是否存在
```

`docker/sandbox/` 下的文件或 `cli_tools/sandbox_requirements.txt` 改过之后要重建镜像。Agent 用的 `dra-*` 命令行工具不打进镜像，每轮开始时装入，所以只改这些工具不用重建。

## 和 e2b 模式的区别

- **结果文件**直接从本机磁盘提供，不上传。旧回答里的文件卡片显示的是文件**当前**的内容；文件删掉了就是 404。公开分享页上不显示结果文件。
- **工作区没有大小上限**，占的是本机磁盘。不用的对话从侧边栏删掉，它的目录会一起删除。
- **以前 e2b 时期的对话**第一次打开时会把快照下载到本机目录（需要还配着 OSS）。从 Docker 模式切回 e2b 模式的情况没有处理。
- **电脑操作**仍然用 e2b 的云端桌面，需要 `e2b_api_keys`。
- 后端每轮都会重新调用 docker：先启动后端、之后再打开 Docker 或构建镜像，都不用重启后端。只有在后端启动之后才**安装** Docker 的情况，需要重启后端。

## 常见问题

| 现象 | 处理 |
|------|------|
| `start.sh` 提示「Docker 未运行」 | 启动 Docker Desktop / OrbStack / colima |
| `start.sh` 提示「沙箱镜像还没构建」 | `bash scripts/build_docker_sandbox.sh` |
| 对话报 `Docker image 'dra-sandbox:local' not found` | 同上；`DRA_DOCKER_IMAGE` 改过的话，用同一份 `.env` 运行构建脚本 |
| 对话报 `` `docker` not found `` | 安装 Docker，或在 `.env` 里设 `DRA_DOCKER_BIN`，然后重启后端 |
| 构建时拉取基础镜像失败（`docker-credential-desktop`） | 构建脚本会把 docker 所在目录加进 PATH；仍然失败的话，先手动运行一次 `docker pull python:3.12-slim-bookworm` |
| 构建时连不上 Docker Hub（`registry-1.docker.io` 超时） | 在 `.env` 设 `DRA_DOCKER_BASE_IMAGE=public.ecr.aws/docker/library/python:3.12-slim-bookworm`（或别的镜像源），再跑构建脚本 |

设计细节（容器生命周期、只读挂载、凭据代理、容器丢失后自动重建等）见 [architecture/sandbox.md](architecture/sandbox.md) 的 “Local Docker backend” 一节。
