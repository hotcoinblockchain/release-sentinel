# Release Sentinel

Release Sentinel 在单台机器上监控 GitHub、GitLab、通用 Git、静态官网页面和 HTTP 下载目录。Django Admin 提供配置、运行状态和历史查看。独立 worker 执行检测，并通过通用 HTTP Webhook、飞书／Lark 或 Telegram 投递通知。

## 安装和启动

使用 macOS 或 Linux、Python 3.12 和 SQLite3。项目使用 Django 5.2 LTS 和 HTTPX，通过 `pyproject.toml` 安装。网页来源使用 `regex` 在匹配时执行超时控制，使用 `packaging` 按 PEP 440 比较版本。通用 Git 模式另需系统 Git 2.31 或更新版本，使用 SSH 时需要 OpenSSH。在仓库根目录执行以下命令。

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
python manage.py migrate
python manage.py init_roles
python manage.py createsuperuser
python manage.py runserver 127.0.0.1:8000
```

打开后台并用刚创建的管理员账号登录。用户菜单提供退出操作。 [本地后台](http://127.0.0.1:8000/admin/)

在另一个终端进入仓库根目录，启动 worker。两个进程应使用同一个 SQLite 文件。凭证和 Webhook 地址由 worker 的环境提供。

```bash
source .venv/bin/activate
python manage.py monitor_worker
```

调试单个启用的任务时，先停止 worker，再同步执行一次检测。任务 ID 可从后台任务详情页的 URL 读取。该命令保存检测结果和新增待投递记录，投递由 worker 处理。

```bash
python manage.py check_monitor --task-id 1
```

两个入口共用数据库旁的 `<数据库文件名>.executor.lock`。worker 已运行时，请使用后台排队检查。执行器退出时由操作系统释放文件锁。

### 升级已有数据库

先停止使用旧代码的 Web、worker 和正在执行的单次检查。在仓库根目录激活原虚拟环境，并设置与原进程相同的 `SENTINEL_DB_PATH`。备份 SQLite 数据库后，用新代码执行迁移，再启动新版 Web 和 worker。原有任务、基线、历史、排队记录及可用缓存随数据库保留。

```bash
source .venv/bin/activate
python - <<'PY'
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

db = Path(os.environ.get("SENTINEL_DB_PATH", "db.sqlite3")).expanduser().resolve()
stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
backup = db.with_name(f"{db.name}.before-upgrade-{stamp}.bak")
with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True) as current, sqlite3.connect(backup) as copy:
    current.backup(copy)
print(backup)
PY
python -m pip install -e .
python manage.py migrate
python manage.py init_roles
```

## 配置任务和通知

1. 如需通知，在「通知通道」新增并启用通道。在「地址环境变量」填写变量名，例如 `SENTINEL_WEBHOOK_LOCAL`。该变量的值是 worker 可访问的 HTTP 或 HTTPS URL。
2. 在「监控任务」新增任务，填写名称并选择数据源，按下文配置目标及通知通道。仓库任务可勾选相应检测项。网页和目录任务自动使用 Version 检测。默认检查周期为 15 分钟。启用 Commit 时请填写分支名，例如 `main` 或 `release/1.x`。
3. 在任务列表勾选任务并执行「立即检查所选任务（加入队列）」。页面显示「已排队」，实际结果由 worker 写入。首次成功检查建立基线，后续变化才产生事件和通知。
4. 在「检测项」查看各项基线摘要、最近成功时间和错误。「已观测对象」「更新事件」「投递记录」及「Worker 心跳」分别展示观测记录、变化、通知处理结果和 worker 最近活动。后台时间使用 UTC。

| 数据源 | 检测能力 | 认证 |
| --- | --- | --- |
| GitHub | Commit、Release、Tag | 匿名或 Token |
| GitLab API | Commit、Release、Tag | 匿名或 `PRIVATE-TOKEN` |
| 通用 Git | Commit、Tag | HTTPS 匿名／用户名与 Token，或 SSH agent／密钥文件 |
| 官网网页 | Version，匹配响应文本 | 公开 HTTP(S) |
| HTTP 下载目录 | Version，匹配文件名或目录名 | 公开 HTTP(S) |

保存后可在任务列表执行「测试连接／提取预览（加入队列）」。worker 按该任务的来源、凭证和检测范围验证读取能力。任务详情显示测试结果和错误。网页来源还显示请求状态、最终 URL、匹配及过滤统计、样例和选中版本，详情会提示样例截断。暂停任务也可测试和预览。预览属于独立操作，无版本事件、基线更新或 Webhook 投递。修改网页来源或提取规则后，已有预览会标为过期。

### GitHub

选择「GitHub API」，分别填写仓库 Owner 和仓库名。

公开仓库可将「Token 环境变量」留空，worker 会匿名访问。私有仓库使用具备目标仓库访问权限的 Token。例如，在 worker 环境中设置 `SENTINEL_GITHUB_TOKEN`，在任务中填写 `SENTINEL_GITHUB_TOKEN`。细粒度 Token 应覆盖目标仓库，并满足所用 GitHub 接口的读取权限。 [GitHub 细粒度 Token 权限](https://docs.github.com/en/rest/authentication/permissions-required-for-fine-grained-personal-access-tokens)

已配置的变量缺失、为空或无效时，相应检测项会记录配置错误并保留已有基线。轮换 Token 后重启 worker，新 Token 使用不同的缓存身份。同一 Token 的仓库访问权限发生变化时，可在任务中把「授权范围版本」从 `v1` 改为 `v2`，以换用新的缓存身份。认证引用或范围版本调整保留业务基线和历史。

### GitLab API

选择「GitLab API」，在对应字段填入 API 地址和项目。GitLab.com 任务可使用 `https://gitlab.com/api/v4` 或将 API 地址留空。自建实例可填写 `https://gitlab.example.org/forge` 或 `https://gitlab.example.org/forge/api/v4`，路径前缀 `/forge` 会保留。项目填写数字 ID，例如 `12345`，或完整路径 `group/subgroup/project`。分支和项目路径使用原始文本，应用负责 URL 编码。搬迁或更名后请填写当前路径或使用项目 ID。 [GitLab REST API](https://docs.gitlab.com/api/rest/)

公开项目可将「Token 环境变量」留空。认证访问时，在 worker 环境中提供 `SENTINEL_GITLAB_TOKEN` 的值，并在后台填入变量名 `SENTINEL_GITLAB_TOKEN`。应用使用 `PRIVATE-TOKEN` 请求头，缺少已引用的变量会报配置错误。自建实例使用私有 CA 时，可通过 worker 的 `SSL_CERT_FILE` 设置可信 CA 文件。 [GitLab API 认证](https://docs.gitlab.com/api/rest/authentication/)

GitLab Release 以 `released_at` 到达为发布条件。未来发布会在后续检查重新评估，即使 API 返回 304。可分别设置「GitLab Release 包含模式」和「GitLab Release 排除模式」，对 `tag_name` 使用区分大小写的 glob，排除优先。留空时接受所有已到期的标签名。若项目的 RC 标签包含 `-rc`，可使用 `*-rc*` 排除这些标签。 [GitLab Releases API](https://docs.gitlab.com/api/releases/)

### 通用 Git

选择「通用 Git」并填写远程地址。可监控 GitHub、GitLab 或其他支持的 Git 仓库，以系统 `git ls-remote` 读取引用。只勾选 Commit、Tag 或两者。 [Git ls-remote](https://git-scm.com/docs/git-ls-remote)

- HTTPS 例如 `https://git.example.org/group/project.git`。公开仓库选择「匿名 HTTPS」。认证访问选择「HTTPS 用户名和 Token」，在 worker 环境中提供 `SENTINEL_GIT_USERNAME` 和 `SENTINEL_GIT_TOKEN`，再将两个变量名分别填到后台用户名和 Token 字段。 [Git 凭证](https://git-scm.com/docs/gitcredentials)
- SSH 例如 `git@git.example.org:group/project.git` 或 `ssh://git@git.example.org:2222/group/project.git`。预先核对服务器主机密钥，将验证过的主机密钥写入 worker 用户的 `~/.ssh/known_hosts`。非默认端口的条目使用 `[git.example.org]:2222`。远程地址需写明主机以及所需的用户、端口。
- 选择 SSH agent 时，先将密钥加入 agent，并让 worker 继承 `SSH_AUTH_SOCK`。选择 SSH 密钥文件时，在 worker 环境中将 `SENTINEL_GIT_SSH_KEY` 设为密钥文件的绝对路径，然后在后台填写变量名 `SENTINEL_GIT_SSH_KEY`。密钥权限须符合 OpenSSH 要求。需要口令的密钥可先加载到 agent。SSH 使用非交互模式及当前用户的默认信任文件，依赖 SSH 配置别名的仓库应改填完整地址。

Git 引用提供分支或标签和对象 ID。Git 模式的提交说明、作者、上游提交时间与网页详情链接保持空值，事件仍记录仓库地址和系统发现时间。附注标签按解引用后的最终目标比较，同时保留原始对象 ID。

### 官网网页与 HTTP 下载目录

在「网页与下载目录」填写 HTTP(S) 地址、版本提取正则及规则。正则的命名捕获组 `(?P<version>...)` 必填。官网匹配静态 HTML 或纯文本，可用 `(?P<url>...)` 捕获链接，省略时使用源页面。目录使用 HTML 链接的解码后末段名称进行匹配，目录末尾斜杠、查询和片段不参与匹配。实际关联链接保留查询，去掉片段。相对链接基于最终响应地址解析。

版本身份默认只移除首尾空白，可勾选去掉单个 `v` 或 `V`。`1.0`、`1.0.0` 和 `1.0+vendor` 各自保留。版本包含及排除模式以规范化后的版本作为输入，目录条目包含及排除模式以解码后的文件名或目录名作为输入。两者使用区分大小写的 glob，排除优先。预发布由项目的命名规则筛选，例如用 `*rc*` 排除含 `rc` 的版本。

| 结果策略 | 用法 |
| --- | --- |
| `single` | 网页默认。归并后只允许一个版本，多个版本报歧义。后续与上次成功选中的版本比较，回退也记录变化。 |
| `max` | 按 PEP 440 选出最大版本，`1.10` 大于 `1.9`。遇到不可解析版本或最大值相等且身份不同会报错。后续按选中版本比较。 |
| `all` | 目录默认。记录此前未观测过的版本，包括后来出现的旧维护分支版本。条目移除、同版本重新出现、链接顺序变化或补充安装包不会再次通知。 |

首次成功正式检测静默建基线。零匹配或没有有效版本捕获时记录采集错误并保留旧状态。有效捕获全部被过滤时显示「无符合条件版本」。`single` 和 `max` 保留旧值或等待有效首个结果，`all` 可成功观察空集并保留历史集合。修改 URL、正则、规范化、筛选或策略后，下一次成功正式检测按新范围静默建立基线。名称、周期和通道的调整保留基线。逐规则条件缓存可以复用有效解析结果，读取或提取失败保留最近有效状态。

执行以下本地样本服务后，可以直接复制三个示例配置。服务只提供静态索引样本。

```bash
python3.12 -u - <<'PY'
from http.server import BaseHTTPRequestHandler, HTTPServer

pages = {
    "/current": '<p>Current version: <a href="downloads/widget.zip">v1.10.0</a></p>',
    "/files/": '<a href="widget-1.10.0-linux-x86_64.tar.gz">Linux</a> '
               '<a href="widget-1.10.0-win64.zip">Windows</a>',
    "/bitcoin/": '<a href="bitcoin-core-30.2/">30.2</a> '
                 '<a href="bitcoin-core-31.0rc1/">31.0rc1</a>',
}

class Samples(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path not in pages:
            self.send_error(404)
            return
        body = pages[self.path].encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

HTTPServer(("127.0.0.1", 9001), Samples).serve_forever()
PY
```

#### 官网当前版本

- 数据源选「官网页面正则」，地址填 `http://127.0.0.1:9001/current`。
- 策略选 `single`，勾选去掉单个 `v` 或 `V` 前缀。样本选中 `1.10.0` 并保留下载链接。

```text
Current version:\s*<a href="(?P<url>[^"]+)">(?P<version>v[0-9]+(?:\.[0-9]+)+)</a>
```

#### 普通下载文件目录

- 数据源选 HTTP 下载目录，地址填 `http://127.0.0.1:9001/files/`。
- 策略选 `all`，条目类型选仅文件。样本中 Linux 和 Windows 安装包归并到 `1.10.0`，保留两个链接。

```text
^widget-(?P<version>[0-9]+(?:\.[0-9]+)+)-(?:linux-x86_64|macos-aarch64|win64)\.(?:zip|tar\.gz)$
```

#### Bitcoin Core 版本目录

- 数据源选 HTTP 下载目录，地址填 `https://bitcoincore.org/bin/`。复现样本可使用 `http://127.0.0.1:9001/bitcoin/`。 [Bitcoin Core 下载索引](https://bitcoincore.org/bin/)
- 策略选 `all`，条目类型选仅目录，版本排除模式填 `*rc*`。样本会选中 `30.2`。目录出现只表示观测到该版本目录条目。应用仅读取当前索引页，并记录该页上的关联地址。

```text
^bitcoin-core-(?P<version>[0-9]+(?:\.[0-9]+)+(?:rc[0-9]+)?)$
```

每个目录任务使用一个软件的命名范围。当前网页来源支持静态、公开的 HTTP(S) 内容，目录扫描限于单个索引页。HTTP 响应支持原文和 gzip，按响应声明的字符集解码，未声明时用 UTF-8。响应体、重定向、候选和匹配数量都有上限，正则受整轮提取预算约束。达到限制时本轮失败，保持上一次有效观测。正则长度上限为 1,024 字符，版本捕获上限为 256 字符。

### 本地 Webhook 测试

在单独的终端启动一个本地接收器。它会打印收到的 JSON 并返回 HTTP 204。

```bash
python3.12 -u - <<'PY'
import json
from http.server import BaseHTTPRequestHandler, HTTPServer


class Receiver(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        print(json.loads(body))
        self.send_response(204)
        self.end_headers()


with HTTPServer(("127.0.0.1", 9000), Receiver) as server:
    server.serve_forever()
PY
```

在 worker 的终端设置地址后启动或重启 worker。

```bash
export SENTINEL_WEBHOOK_LOCAL='http://127.0.0.1:9000/release-sentinel'
python manage.py monitor_worker
```

在「通知通道」选中使用 `SENTINEL_WEBHOOK_LOCAL` 的通道，执行「发送测试通知（加入队列）」。接收器应看到 `event_type` 为 `test` 的 JSON，「投递记录」应显示 HTTP 204 和「已送达」。

Webhook 以实际 HTTP POST 发送 JSON，任意 HTTP 2xx 均视为成功。更新消息包含 `event_id`、任务名、仓库、检测类型、事件类型、适用的旧值和新值、详情链接、发现时间以及可获取的上游时间。GitLab 和通用 Git 事件另含 `source`，值分别为 `gitlab` 和 `git`。已配置的地址变量缺失、为空或无效时，投递会记录配置错误。修复地址并重启 worker 后，可在「投递记录」选中失败记录执行「排队补发失败的通知」。

## 通知和运维

### 凭据和通道

在「凭据引用」新建别名，选择用途并填环境变量名。例如创建别名 `ops-lark-url`，用途选 Webhook 地址，变量名填 `SENTINEL_LARK_URL`。实际地址、Token、签名密钥等由 worker 的 shell 或服务环境提供，后台保存引用信息。任务和通道也可以继续使用原有的环境变量名字段。两者都填时，凭据引用优先。修改部署环境后通常要重启 worker。绑定中的凭据无法直接删除。

| 通道 | 配置 |
| --- | --- |
| 通用 Webhook | 选择地址凭据，或在「地址环境变量」填写 `SENTINEL_WEBHOOK_LOCAL`，将实际 HTTP(S) 地址配置到 worker。接收任意 HTTP 2xx 时视为成功。 |
| 飞书／Lark | 使用机器人设置中提供的实际 Webhook URL，例如让地址凭据引用 `SENTINEL_LARK_URL`。开启签名时，将机器人签名密钥通过 `SENTINEL_LARK_SIGNING_SECRET` 提供，并绑定签名密钥凭据。可填固定前缀以满足机器人关键词要求。每次尝试生成新的签名，平台业务状态成功后才标记送达。 |
| Telegram | 将 Bot Token 放入 `SENTINEL_TELEGRAM_TOKEN`，绑定 Bot Token 凭据。聊天 ID 可填写数字形式，例如 `-1001234567890`，或支持的 `@username`。论坛话题可填写正整数话题 ID。通过 Bot API `sendMessage` 发送纯文本，按响应中的 `ok` 判断成功。 |

同一任务可绑定多个通道。飞书／Lark 和 Telegram 发送受限长度的纯文本摘要，完整事件保留在历史中。 [飞书自定义机器人](https://open.feishu.cn/document/client-docs/bot-v3/add-custom-bot) · [Lark 自定义机器人](https://open.larksuite.com/document/client-docs/bot-v3/add-custom-bot) · [Telegram sendMessage](https://core.telegram.org/bots/api#sendmessage)

「测试连接／提取预览」读取数据源，保持基线和通知记录独立。「发送测试通知」会通过 worker 向所选通道发出一条明确标为测试的消息。管理员可以显式测试停用通道，通道仍处于停用状态。

网络错误、超时、HTTP 408、429 和 5xx 最多自动重试三次，分别在失败后 1、5、15 分钟安排下一次尝试。有效且更晚的 `Retry-After` 或 Telegram `retry_after` 优先。共享机器人或通知目标进入冷却后，该目标的其他投递也延期。一个通道失败不影响其他通道。人工补发启动新一轮尝试，并记录时间和次数。请求超时或 worker 在发送后异常退出可能导致重复，接收端可使用 `event_id` 去重。

停用通道会保留已有队列，恢复启用后继续投递。存在待投递或重试记录时，通道类型、目标和指向目标的凭据环境变量名不能修改。目标修改后，旧目标的历史失败记录无法再补发。部署环境中的地址变更由运维人员控制，换群时使用一个新通道和独立的地址引用。

### 角色

运行 `python manage.py init_roles` 幂等创建角色组。普通后台账号需在 Django 用户管理中启用「职员状态」并手动分配组，初始化不会给现有账号自动分组。

| 角色 | 能力 |
| --- | --- |
| 超级管理员 | 配置任务、重建基线、导入导出、管理通道与凭据、发送测试通知和管理账号。 |
| Release Sentinel 运维操作员 | 查看运行信息、批量启停、排队正式检查或连接预览、人工补发。 |
| Release Sentinel 只读用户 | 查看任务、历史、运行概览、心跳和投递结果。 |

### 故障告警与运行概览

在任务中勾选「运行故障告警」并设置连续失败阈值，默认 3 次。升级后该开关默认关闭。各检测项独立计数，到阈值产生一次故障事件；同一周期持续失败仅更新状态，首次正式成功时产生对应恢复。有效 304 和解析成功但筛选为空都属于成功。暂停、已有冷却造成的跳过以及测试连接和预览不会操作计数。关闭告警或结束监控范围时会取消失去意义的未完成告警投递，版本通知照常保留。

恢复只发给仍绑定、目标仍相同且已有本周期故障投递的通道。该通道的故障投递待处理或重试期间，恢复消息等待。其他通道继续处理。人工补发历史故障保留原发生时间和周期。

在任务列表打开「运行概览」，可查看各检测项最近成功和错误、活动故障周期、限流、通道与投递结果、worker 心跳等。心跳超时只在页面展示。

### 配置导入和导出

超级管理员可从任务列表导出所选任务的 JSON，或通过「导入任务配置」上传或粘贴 JSON。先预览，确认后服务端重新校验整个批次并在同一事务内新增。导入任务均暂停，无基线。重复 UUID、缺失别名或不合法项会拒绝整批。每份配置最多 100 个任务及 512 KiB。

```json
{
  "format_version": 1,
  "tasks": [
    {
      "config_id": "60c45a14-1c6b-4b88-ad1d-af51da0dc074",
      "name": "官网版本",
      "software_group": "示例",
      "source": "web",
      "interval_minutes": 15,
      "failure_alerts_enabled": true,
      "failure_threshold": 3,
      "target": {"web_url": "https://releases.example.org/current"},
      "channels": ["operations-webhook"],
      "detections": {"version": {"pattern": "Version (?P<version>[0-9.]+)", "strategy": "single"}}
    }
  ]
}
```

示例中的 `operations-webhook` 需提前创建为通道别名。配置使用稳定 UUID、通道或凭据别名以及来源规则。历史、缓存、实际秘密和数据库行 ID 留在原系统。导入完成后可通过任务列表批量启用并排队执行。

## 观测范围

- Commit 每轮最多记录一次指定分支 HEAD 变化，包含旧 SHA、新 SHA 和可获取的提交说明、链接。两次观测之间的中间提交不在观测范围内。
- Release 按来源内稳定标识和发布条件识别，多条新发布分别保存，维护分支的发布不受版本号大小影响。GitHub 草稿始终排除，预发布默认排除，可在任务中启用。符合规则的 GitHub 预发布转正式时可记录正式发布事件。
- Tag 记录新增名称及目标对象 ID，同名标签的目标变化单独记录。包含和排除各接受一个区分大小写的 glob 模式，排除优先。留空可监控所有标签。
- 各检测项分别保存基线、最近有效观测和错误。取消勾选保留历史和基线，重新勾选同一规则时继续比较。修改某项规则只重建该项基线，切换仓库或来源会重建对应基线。暂停后恢复、改名、调整周期或变更通知绑定保留基线。在「检测项」列表可手动重建所选范围的基线。
- API 的 Release 和 Tag 按完整列表扫描，每页最多 100 条，每种检测默认最多扫描 100 页。有效空列表可建立空基线。分页失败或到达上限后仍存在下一页时，记录检测错误并保留上一次完整基线。历史以实际完成的观测为准，覆盖新增与上述变化类型。
- HTTP 来源按请求和页保存上游实际提供的 ETag、Last-Modified、有效解析结果及分页信息。重启后可继续发送条件请求。GitLab 限流按实例延期，其他来源可继续执行。GitHub REST API 固定为 `2026-03-10`。 [API 版本](https://docs.github.com/en/rest/about-the-rest-api/api-versions) · [GitHub 请求最佳实践](https://docs.github.com/en/rest/using-the-rest-api/best-practices-for-using-the-rest-api)

## 环境设置

环境变量由启动进程的 shell 或服务管理器提供。

| 变量 | 默认值 | 用途 |
| --- | --- | --- |
| `SENTINEL_DB_PATH` | 当前目录的 `db.sqlite3` | SQLite 文件。跨终端启动时可指定同一个绝对路径。 |
| `SENTINEL_DEBUG` | `1` | 本地开发调试模式。 |
| `SENTINEL_SECRET_KEY` | 开发用内置值 | 设置 `SENTINEL_DEBUG=0` 时必填。 |
| `SENTINEL_ALLOWED_HOSTS` | `127.0.0.1,localhost,[::1]` | 允许的 Django 主机名，以逗号分隔。 |
| `SENTINEL_GITHUB_MAX_PAGES` | `100` | GitHub 每种分页检测的页数上限。 |
| `SENTINEL_GITHUB_MIN_REQUEST_INTERVAL` | `1.0` | GitHub 请求的全局最小间隔，单位为秒。 |
| `SENTINEL_GITHUB_TIMEOUT` | `10.0` | GitHub 请求的 HTTPX 超时，单位为秒。 |
| `SENTINEL_GITLAB_MAX_PAGES` | `SENTINEL_GITHUB_MAX_PAGES` | GitLab 每种分页检测的页数上限。 |
| `SENTINEL_GITLAB_TIMEOUT` | `10.0` | GitLab 请求的 HTTPX 超时，单位为秒。 |
| `SENTINEL_GIT_TIMEOUT` | `15.0` | 通用 Git 单次命令的超时，单位为秒。 |
| `SENTINEL_WEB_TIMEOUT` | `10.0` | 网页及目录 HTTPX 超时，单位为秒。 |
| `SENTINEL_WEB_TOTAL_TIMEOUT` | `20.0` | 网页及目录单轮 HTTP 获取的总超时，单位为秒。 |
| `SENTINEL_WEB_MAX_BYTES` | `2097152` | 解压后响应体上限，单位为字节。 |
| `SENTINEL_WEB_MAX_REDIRECTS` | `5` | 重定向次数上限。 |
| `SENTINEL_WEB_MAX_CANDIDATES` | `5000` | 有效版本候选及目录链接各自的数量上限。 |
| `SENTINEL_WEB_MAX_MATCHES` | `5000` | 单轮版本正则匹配数量上限。 |
| `SENTINEL_WEB_REGEX_TIMEOUT` | `0.5` | 单轮提取预算，含匹配、筛选和排序，单位为秒。 |
| `SENTINEL_WEBHOOK_TIMEOUT` | `10.0` | Webhook 请求的 HTTPX 超时，单位为秒。 |
| `SENTINEL_WORKER_POLL_INTERVAL` | `5.0` | 每次 worker 循环结束后的等待时间，单位为秒。 |
| `SENTINEL_WORKER_STALE_AFTER` | `300.0` | 运行概览将 worker 心跳标为过期的时间，单位为秒。 |
| `SENTINEL_WORKER_BATCH_SIZE` | `5` | 每轮最多执行的任务数。 |
| `SENTINEL_DELIVERY_BATCH_SIZE` | `20` | 每轮最多处理的投递数。 |

以上启动命令适用于本地开发及单机试用。正式部署需要生产级 WSGI 服务、TLS、静态文件服务及进程监管。 [路线图](docs/ROADMAP.md) · [验证状态](docs/STATUS.md)

## PyPI 发布

发布 workflow 支持版本标签和手动运行。配置 Trusted Publishing、查看构建产物和本地验证的方法见发布说明。 [PyPI 发布说明](docs/RELEASING.md)
