# Security policy / 安全说明

## Reporting a vulnerability / 报告漏洞

**Please do not open a public issue.** Use GitHub's private vulnerability reporting: the repository's **Security** tab → **Report a vulnerability**. Only the maintainer sees it.

**请不要开公开 issue。** 用 GitHub 的私密漏洞报告：仓库的 **Security** 页 → **Report a vulnerability**，只有维护者能看到。中英文都可以。

Please include / 请尽量写明：

- what an attacker can do, and from where (no account, another account, the same network, a web page the agent reads) / 攻击者能做到什么，从哪里发起；
- steps or a proof of concept, against your own instance only / 复现步骤（只在你自己的部署上测）；
- the commit, the sandbox backend (`docker` / `e2b`) and anything unusual in `.env`, **without keys** / 版本、沙箱后端和特殊配置，**不要带密钥**。

This is a small project kept by one person: expect a first answer within about a week. You will be told when it is fixed, and credited if you wish. / 这是个人维护的小项目，一般一周内回复；修好会告诉你，愿意的话会署名致谢。

## Supported versions / 支持范围

Only the latest commit on `main`. / 只维护 `main` 的最新代码。

## What counts / 哪些算漏洞

In scope: reading or changing another account's data; anything reachable without logging in; reaching the host from the server side (SSRF, path traversal); credentials leaking into a sandbox, a log, a share page or the browser; a main-line turn nobody typed (a reminder, a timer, a watch, a task result), or a task it started, using a signed-in connector's write tools; script execution on the app's origin.

Known limits, not vulnerabilities by themselves: the Docker backend isolates only as a container does and is for a single-user machine; a model can be misled by what it reads (the boundaries that contain this are in scope); a turn the owner typed, the tasks it starts, and a scheduled task outside the main line (for the connectors picked for it) have full access to connectors by design; whoever runs the host can read everything on it. See [docs/architecture/security.md](docs/architecture/security.md).

属于：读到或改到别的账号的数据；不登录就能触达的问题；服务端请求伪造、路径穿越；凭据泄漏到沙箱、日志、分享页或浏览器；主线里没有人打字的轮次（提醒、定时、盯梢、任务结果）或它开的任务，用到了需要登录的连接器的写工具；在应用源上执行脚本。

已知限制（本身不算漏洞）：Docker 后端只有容器级隔离，只适合单人机器；模型可能被它读到的内容误导（但约束后果的边界属于范围内）；主人打字发起的轮次、它开的任务，以及不进主线的定时任务（对为它勾选的连接器），按设计就有连接器的全部权限；能登录宿主机的人能看到上面的一切。
