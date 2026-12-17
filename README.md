# Release Sentinel

Release Sentinel 在单台机器上监控 GitHub、GitLab、通用 Git、静态官网页面、HTTP 下载目录、Docker Hub、PyPI、npm 和 Maven Central。Django Admin 提供配置、运行状态和历史查看。独立 worker 执行检测，并通过通用 HTTP Webhook、飞书／Lark、Telegram、钉钉互动卡片和 Bark 投递通知。

## 安装和启动

使用 macOS 或 Linux、Python 3.12 和 SQLite3。项目使用 Django 5.2 LTS 和 HTTPX。网页来源使用 `regex` 在匹配时执行超时控制，使用 `packaging` 按 PEP 440 比较版本。通用 Git 模式另需系统 Git 2.31 或更新版本，使用 SSH 时需要 OpenSSH。

### 从 PyPI 安装

创建一个目录保存数据库和运行配置。在发行版发布后执行以下命令即可在这个目录安装并运行。

```bash
mkdir -p ~/release-sentinel
cd ~/release-sentinel
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install release-sentinel
```

### 从源码安装

在仓库根目录执行以下命令。

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
```

### 首次配置

在运行目录生成 `.env`。源码安装可用 `cp -n .env.example .env` 复制模板，再按注释生成并填写两个密钥。已有部署继续使用原有密钥。 [环境变量模板](.env.example)

也可运行以下命令生成最小配置。`.env` 已存在时会保留原文件。

```bash
(
  umask 077
  python3 - <<'PY'
import base64
import secrets

with open(".env", "x", encoding="utf-8") as config:
    config.write(f"SENTINEL_SECRET_KEY={secrets.token_urlsafe(48)}\n")
    key = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()
    config.write(f"SENTINEL_CREDENTIAL_KEY={key}\n")
PY
)
```

### 启动后台和 Worker

在运行目录加载配置并初始化数据库。默认数据库文件是该目录下的 `db.sqlite3`。

```bash
source .venv/bin/activate
set -a
source ./.env
set +a
release-sentinel migrate --noinput
release-sentinel init_roles
release-sentinel createsuperuser
release-sentinel runserver 127.0.0.1:8000
```

打开后台并用刚创建的管理员账号登录。后台使用 Django Unfold，登录后默认进入运行概览。菜单按当前账号的权限显示。运行非调试服务器时，执行 `release-sentinel collectstatic --noinput` 并配置静态文件服务。 [本地后台](http://127.0.0.1:8000/admin/)

点击侧栏中的分组标题可展开或收起该组。页面顶部的「隐藏侧栏」和「显示侧栏」按钮可切换整个侧栏。

在另一个终端进入同一个运行目录，加载同一份配置并启动 Worker。两个进程共用 SQLite 文件及凭据密钥。在后台配置监控所用的访问凭据和通知通道。

```bash
source .venv/bin/activate
set -a
source ./.env
set +a
release-sentinel monitor_worker
```

#### 在后台运行

初始化完成后，可从原运行目录用 [后台脚本](scripts/run-background.sh) 启停 Web 和 Worker。脚本读取当前目录的 `.env`，优先使用 `.venv` 中安装的 `release-sentinel`。需要 Bash、`flock` 和 `curl`。

```bash
bash scripts/run-background.sh start
bash scripts/run-background.sh status
tail -f .release-sentinel/web.log .release-sentinel/worker.log
bash scripts/run-background.sh stop
```

默认使用内置 Web 服务，监听 `127.0.0.1:8000`。可通过 `SENTINEL_WEB_BIND` 改端口或监听地址。退出 SSH 后进程会继续运行。脚本会检查现有数据库和迁移状态，日志和进程记录放在当前目录的 `.release-sentinel/`。

调试单个启用的任务时，先停止 worker，再同步执行一次检测。任务 ID 可从后台任务详情页的 URL 读取。该命令保存检测结果和新增待投递记录，投递由 worker 处理。

```bash
release-sentinel check_monitor --task-id 1
```

两个入口共用数据库旁的 `<数据库文件名>.executor.lock`。worker 已运行时，请使用后台排队检查。执行器退出时由操作系统释放文件锁。

### 使用 Docker Compose

Compose 在同一镜像上运行 Web 和 Worker。Web 启动时迁移数据库并初始化权限组，健康检查通过后 Worker 启动。SQLite 数据保存在两者共用的 `data` 命名卷中。首次在仓库根目录按[首次配置](#首次配置)生成 `.env`，后续启动使用同一份文件。可在文件中设置 `SENTINEL_PORT` 修改宿主机端口，或通过 `TZ=Asia/Singapore` 设置容器时区。

```bash
docker compose up -d --build --wait
docker compose exec web release-sentinel createsuperuser
```

用刚创建的账号登录。Compose 默认在宿主机的回环地址提供 Django 本地服务。[Docker 后台](http://127.0.0.1:8080/admin/)

`docker compose logs -f web worker` 查看日志。使用 `docker compose down` 停止服务并保留数据库卷。

### 升级已有数据库

先停止使用旧代码的 Web、Worker 和正在执行的单次检查。在原运行目录激活虚拟环境并加载原配置，确保使用同一个 SQLite 文件。备份数据库后更新程序并执行迁移，再启动新版 Web 和 Worker。原有任务、基线、历史、排队记录及可用缓存随数据库保留。

镜像和包仓库使用迁移 `monitoring.0010_registry_sources`。继续使用原有的 `SENTINEL_CREDENTIAL_KEY`，以便读取已录入的访问令牌。

`system_settings.0007_llm_fallback_model` 增加可选的备用摘要模型，旧接入和旧备份默认关闭。

首次接入 GitHub Release Notes 摘要时，迁移为旧任务保留关闭状态。`system_settings.0005_llm_output_token_parameter` 为已有接入保留 `max_tokens`。`monitoring.0014_release_summary_provider_deletion` 更新 LLM 引用的删除规则，历史记录随数据库保留。

`monitoring.0015_initial_observation` 将已有任务的首次通知开关设为关闭，并结束旧检测项的首次资格，包括从未检查成功的检测项。

`monitoring.0017_dingtalk_bark_channels` 增加钉钉、Bark 的通道配置和上游投递回执字段。已有通道、任务绑定、历史事件及待投递记录继续保留。

```bash
source .venv/bin/activate
if [ -f .env ]; then
  set -a
  source ./.env
  set +a
fi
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
```

从 PyPI 安装的实例执行 `python -m pip install --upgrade release-sentinel`，源码版在仓库根目录执行 `python -m pip install -e .`。更新后执行以下命令。

```bash
release-sentinel migrate --noinput
release-sentinel init_roles
```

## 管理 API

超级管理员可在「系统设置 → API 管理」为现有用户创建 API Key。Agent 和脚本通过 `Authorization: Bearer <API_KEY>` 调用 `/api/v1/`。任务支持单条增删改查、按 `config_id` 批量新增更新，以及批量删除和排队操作。 [管理 API 与批量示例](docs/API.md)

## 配置任务和通知

1. 如需通知，在「通知管理 → 通知通道」新增通道，选择通知类型后填写对应字段。以通用 Webhook 为例，在「Webhook URL」直接填写 worker 可访问的 HTTP 或 HTTPS 地址。
2. 在「监控管理 → 监控任务」新增任务，依次填写「基本信息」「数据源配置」「检测规则」「检查与网络」「通知与故障告警」。启用 Commit 时填写分支名，例如 `main`。网页和目录任务自动使用版本检测。检查间隔默认为 15 分钟。通知通道支持搜索、多选或清空，开启运行故障告警后可设置连续失败阈值。
3. 单个任务可通过「运行状态」操作启停、立即检查和连接测试。列表勾选记录后，可直接点击底部操作按钮，其他操作可从「更多」展开。「已排队」表示请求已提交，随后由 worker 执行。
4. 从任务的「运行状态」进入该任务的检测项、已观测对象、事件记录和投递记录。需要重建单个基线时，打开对应检测项使用其操作入口。Worker 心跳位于运行概览。后台时间按运行服务的机器系统时区显示。

「监控管理 → 队列记录」集中显示立即检查、连接测试、测试通知和人工补发的状态、结果及失败原因。提交后点击提示中的「已排队」可打开本次批次，批量提交按任务或投递逐条显示。升级时会带入尚未结束的这四类请求，历史结果从新记录启用后开始留存。

后台列表工具栏的「刷新」保留当前已应用的搜索、筛选、排序和分页，清除临时勾选。刷新只读取列表数据。

运行日志和飞书／Lark、Telegram 消息中的时间也使用系统时区。更改机器时区后，重启后台和 worker 使新时区生效。

| 数据源 | 检测能力 | 认证 |
| --- | --- | --- |
| GitHub | Commit、Release、Tag | 匿名或 Token |
| GitLab | Commit、Release、Tag | 匿名或 `PRIVATE-TOKEN` |
| 通用 Git | Commit、Tag | HTTPS 匿名／用户名与 Token，或 SSH agent／密钥 |
| 官网页面正则 | 提取响应中的版本 | 公开 HTTP(S) |
| HTTP 下载目录 | 从文件名或目录名提取版本 | 公开 HTTP(S) |
| Docker Hub | 新 Tag、指定 Tag 的顶层镜像摘要变化 | 匿名或用户名加 PAT |
| PyPI | 新增符合筛选条件的可用版本 | 官方公开索引 |
| npm | 新版本、dist-tag 指向变化 | 匿名或 Bearer Token |
| Maven Central | 新增符合筛选条件的发布版本 | 官方中央仓库 |

保存后可在任务列表执行「测试连接／提取预览（加入队列）」。worker 按该任务的来源、凭证和检测范围验证读取能力。任务详情显示测试结果和错误。网页来源还显示请求状态、最终 URL、匹配及过滤统计、样例和选中版本，详情会提示样例截断。暂停任务也可测试和预览。预览属于独立操作，无版本事件、基线更新或 Webhook 投递。修改网页来源或提取规则后，已有预览会标为过期。

### 首次检查通知当前版本

所有数据源都支持「首次检查通知当前版本」，新建任务默认开启。首次完整成功的正式检查会把符合规则的对象全部纳入基线，每个检测项最多为选中的最新版本、Tag 或当前值建立一条「首次观测」事件。只有已绑定的启用通道会收到通知。批量导入时可关闭此选项，让任务静默建立基线。

- GitHub Release 只监控正式版时优先使用扫描范围内符合规则的 GitHub Latest，其余情况在扫描范围内按 `published_at` 选取。GitLab Release 选择已到 `released_at` 且符合条件的最新发布。同一时间使用上游标识确定顺序。
- GitHub、GitLab 和通用 Git 的 Tag 按完整标签名比较。网页和下载目录的 `all` 按提取出的版本比较，PyPI 按包版本比较。这些模式使用 PEP 440，只从可比较的候选中选出最高版本，例如 `v1.10.0` 高于 `v1.9.0`。
- Docker Hub「新 Tag」支持带镜像变体后缀的版本 Tag。npm「新版本」按 SemVer 比较，构建元数据不影响优先级。Maven Central 优先使用筛选后可用的上游 `release` 或 `latest`，都不可用时按可比较的版本排序。支持比较常见的 `-Final`、`-GA` 和 `-RELEASE` 后缀。
- 分支 Commit、网页或目录 `single`／`max`、npm `dist_tag`、Docker Hub 指定 Tag 摘要直接使用各自检测到的当前值。

升级 `monitoring.0015_initial_observation` 前已有的任务，开关默认关闭，旧检测项均已结束首轮资格。修改开关只保存配置。连接测试、提取预览、暂停、检查失败和扫描不完整均保留首次资格。首次完整检查找不到可选版本时静默建基线，后续发现的新 Tag 或版本按普通新增记录。已处理的检测项重启、重新启用或调整规则后仍保持已处理状态。主动重建基线也会结束尚未使用的首次资格。真正新增的检测项独立处理。首次事件无投递或投递失败时也保留原记录。

### 任务代理

在「系统设置 → 代理管理」添加已有代理。填写名称、唯一别名、协议、地址和端口。有认证时选择「用户名密码」并填写实际值，编辑时可看到已保存的值。密码沿用部署已有的凭据加密密钥。

在代理列表勾选一条记录，点击「测试代理连通性（Google）」。测试从后台 Web 服务经过所选代理访问 Google 的 `https://www.google.com/generate_204`。返回 HTTP 204 时显示耗时。停用的代理也能单独测试，测试不会改变其启用状态。 [Google 连通性检测说明](https://support.google.com/work/android/answer/10513641?hl=en)

- HTTP 通过普通 HTTP 连接代理，可访问 HTTP 或 HTTPS 目标。
- HTTPS 通过 TLS 连接代理服务器，再访问目标。使用私有 CA 时，HTTP 数据源可用 `SSL_CERT_FILE` 或 `SSL_CERT_DIR` 指定受信任 CA。系统 Git 的 HTTPS 代理 CA 文件可通过 `GIT_PROXY_SSL_CAINFO` 或 `SSL_CERT_FILE` 提供。
- SOCKS5 支持用户名密码和无认证，目标域名由代理解析。

代理地址必须能从 worker 所在环境访问。127.0.0.1 指 worker 所在主机或容器，不是打开后台页面的电脑。

在任务的「检查与网络」选择一个已启用的代理或「不使用代理（直连）」。所选代理覆盖定时和手动排队检查、`check_monitor`、连接测试和网页预览，包括分页和重试。通用 Git 的 HTTPS 仓库由系统 Git 使用代理，SSH 仓库由 OpenSSH 经 HTTP CONNECT、HTTPS CONNECT 或 SOCKS5 转发，继续验证 TLS 证书和 SSH 主机密钥。通知发送使用独立网络配置。

停用代理后，已有绑定继续显示并可解除，运行时会记录失败。代理不可达或认证失败也会记录失败。删除代理前需解除所有任务引用。切换或移除任务代理会在后续执行生效，保留业务基线和历史。

升级后旧任务默认直连，采集不再继承进程的 `HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY` 或 `NO_PROXY`。原先依赖环境代理的任务，需要创建相应代理并在任务中明确选择。

### 镜像和包仓库

以下示例可直接填入任务表单。未列出的选择使用默认值。按需要在「检查与网络」选择代理，在「通知设置」绑定通道。

| 数据源 | 来源连接 | 监控内容 |
| --- | --- | --- |
| Docker Hub | 镜像仓库 `nginx`，保存为 `library/nginx` | 新 Tag，可选包含模式 `1.*` |
| Docker Hub | 镜像仓库 `library/nginx` | 指定 Tag 摘要，目标 Tag `latest` |
| PyPI | 包名 `requests` | 新版本，默认排除预发布、开发版和所有文件均已撤回的版本 |
| npm | 包名 `@babel/core`，Registry `https://registry.npmjs.org/` | 新版本，默认排除预发布 |
| npm | 包名 `react`，Registry 留空使用官方地址 | dist-tag 指向，目标标签 `latest` |
| Maven Central | groupId `org.apache.commons`，artifactId `commons-lang3` | 新版本，可用 glob 筛选 RC、Beta 等命名 |

Docker Hub 使用 Registry V2。新 Tag 模式按完整分页结果和 Tag 名称检测新增。同名 Tag 的内容变化可用指定 Tag 摘要模式检测。指定 Tag 使用 manifest HEAD 的顶层 Docker 或 OCI 摘要，多架构镜像比较整个索引。没有有效摘要时会记录失败。公开读取也可能向 Docker 的认证服务换取临时 Bearer Token，认证和 Registry 请求都走同一个任务代理。配置认证时，填写 Docker Hub 用户名和 PAT。 [Docker Registry 认证](https://docs.docker.com/reference/api/registry/auth/)

「新 Tag」首次检查应用包含和排除规则后，按 PEP 440 的版本顺序选择一项，例如 `v1.10.0` 高于 `v1.9.0`。可以识别 `1.2.3-alpine` 这类镜像变体，同一版本优先选择版本段更完整的 Tag，其次优先选择无镜像变体后缀的 Tag。`latest`、`stable` 等无版本号的 Tag 与其他符合筛选规则的历史 Tag 一起建立基线。没有可比较版本时，首轮静默完成。后续仍按现有筛选规则检测新增 Tag。

PyPI 使用官方 Simple JSON 索引并按 PEP 440 归并版本。一个版本须有可识别的发行文件，同一版本补传 wheel 不产生新事件。npm 使用包元数据及 SemVer，支持保留路径前缀的兼容 Registry。dist-tag 模式比较实际指向，升版、降版和回退都会记录。Maven Central 按坐标读取 artifact 级 `maven-metadata.xml`，比较版本集合并排除 SNAPSHOT。四种来源都只读取元数据。 [PyPI Simple API](https://docs.pypi.org/api/index-api/) · [npm Registry 元数据](https://github.com/npm/registry/blob/main/docs/responses/package-metadata.md) · [Maven 元数据](https://maven.apache.org/repositories/metadata.html)

Docker PAT 和 npm Token 直接填在对应的任务表单中，使用部署原有的凭据密钥加密保存。编辑时显示实际值。选择匿名会清除这项认证。任务 JSON 保留认证模式和 Docker 用户名，导入带认证的任务后需补填令牌再启用。加密配置备份可还原已保存的令牌。

保存后用任务列表的「测试连接／提取预览（加入队列）」查看识别出的项目、模式、直连或代理、版本样例、筛选统计、缓存和读取是否完整。暂停任务也可预览。新增模式建立首轮基线并累计记录已观测身份，临时消失再出现不会重复告警。修改网络认证或代理保留基线，修改监控对象或检测规则后使用新基线。

仓库元数据默认单个请求超时 15 秒、解压后正文上限 32 MiB，Docker Tag 默认最多读取 100 页。分页或解析失败会保留上一次有效基线。

### GitHub

选择「GitHub」，粘贴仓库首页或 HTTPS 克隆链接，例如 `https://github.com/owner/repository`。

公开仓库可保持「匿名访问」。认证访问时，在「凭据」中新增一条「API Token」凭据，粘贴实际 Token 并保存。回到任务，选择「使用 API Token」和刚保存的凭据。细粒度 Token 应覆盖目标仓库，并具备检测所用 GitHub 接口的读取权限。 [GitHub 细粒度 Token 权限](https://docs.github.com/en/rest/authentication/permissions-required-for-fine-grained-personal-access-tokens)

GitHub Release 默认扫描前 3 页，每页最多 100 条。新建或编辑任务时，可将「GitHub Release 最大扫描页数」设为 1 至 10。已保存的更大值按 10 页执行。带 Token 的任务使用 GraphQL 按 Release 创建时间倒序分页，匿名任务按 GitHub REST 的返回顺序分页，两种方式共用同一上限。筛选在读取页面后执行，适用范围以本轮取到的记录为准。调整页数后，任务继续使用已有的 Release 去重记录。扩大扫描范围时，首次观测到的旧 Release 也可能产生发布事件。 [GitHub GraphQL 排序](https://docs.github.com/en/graphql/reference/releases#releaseorderfield) · [GitHub REST 分页](https://docs.github.com/en/rest/releases/releases#list-releases)

勾选 Release 后，可分别选择「通知中显示 Release 标题」和「通知中显示 Release notes」，默认两项都开启。说明取自列表响应，最多保留前 256 个字符，超长以 `…` 标记。修改这两个选项只影响之后新生成的通知，保留检测基线和已排队的投递。

在「发布告警强调」中勾选「启用强调模式」后，可按标签编辑默认词库，每行填写一个关键词或词组。检测使用完整原文，不区分大小写，最多显示两个命中标签。严重风险使用 🚨 红色，重要更新使用 ⚠️ 橙色，普通发布使用 🔄 蓝色。飞书显示对应卡片标题背景色，Telegram 使用相同的标题标记。关掉 Release Notes 摘录或 AI 摘要仍可使用强调模式。颜色和标签随事件保存，重试及补发沿用该事件的结果。

Release 的包含和排除规则匹配标签名称。后台每行填写一个区分大小写的 glob。比如要排除标签中含有 `-rc`、`-beta` 或 `nightly` 的版本，在「Release 排除模式」填写以下三行。

```text
*-rc*
*-beta*
*nightly*
```

包含规则留空时接受全部符合发布状态的标签。填写多条时，匹配任一条即可，排除规则优先。`*` 匹配任意长度文本，`?` 匹配单个字符。每个字段最多 20 条，每条最多 255 个字符。仅调整顺序或重复添加同一模式会保留检测基线。Tag、网页版本、目录条目、镜像新 Tag 和包的新版本也支持这套规则。

在后台轮换 Token 后，下次检查使用新值和新的请求缓存身份。同一 Token 的仓库访问权限发生变化时，可在任务中把「授权范围版本」从 `v1` 改为 `v2`，以换用新的缓存身份。认证凭据或范围版本调整保留业务基线和历史。

同一个 Worker 内，GitHub 的定时检查、立即检查、连接测试和摘要补取正文共享串行请求入口。Worker 用 GitHub 的 `/user` 识别 Token 所属账号并缓存账号 ID，同一账号的不同 Token 共用对应 API 的主额度等待时间。GraphQL 和 REST 分别计算主额度。匿名请求按已配置的出口 IP 分组。没有填写出口的路由共用一个匿名额度组。无法识别账号的 Token 使用独立的保守分组。二级限流时 GitHub 请求共同等待 `Retry-After` 或退避时间。 [GraphQL 限额](https://docs.github.com/en/graphql/overview/rate-limits-and-query-limits-for-the-graphql-api) · [GitHub REST API 限额](https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api)

在「监控任务 → 运行状态」或「队列记录」查看限流等待原因和最早执行时间。主额度耗尽后，受影响的检查保留排队状态，额度恢复后继续。Worker 日志记录 HTTP 状态（包括 `200`／`304`）、额度分组、额度剩余量、重置时间和 `Retry-After`，不写入 Token 或发布说明。在可以确认各路由公网出口 IP 时，可使用 `SENTINEL_GITHUB_ANONYMOUS_EGRESS_IPS` 配置 `direct` 和 `proxy:<代理别名>`。共用公网出口的路由填同一个 IP。

#### GitHub 与 GitLab Release Notes 摘要

1. 在「系统设置 → LLM 接入」打开新增表单。Base URL 通常以 `/v1` 结尾。API Key 直接填写并加密保存，支持编辑时回显。无需认证的服务可留空。模型请求可单独选择代理。
2. 填好地址、Key 和代理后，页面在输入结束时自动查询模型列表，新增接入保存前就能查。可编辑的已有接入打开时也会自动加载。用下拉框搜索、选择或直接输入模型 ID。结果为空或查询失败时仍可手动填写，也可点「刷新模型列表」。已有模型值会保留，列表加载后由用户决定是否改选。
3. 保存后在接入列表选中该记录，点击「测试模型」验证所选模型。这会实际请求一次简短生成并显示结果和耗时。获取列表只读取 `/models`。「高级设置」可调整输入输出上限、请求超时和通知等待期限，并选择「输出上限参数」`max_tokens`（默认）或 `max_completion_tokens`。
4. 编辑已选择 Release 检测的 GitHub 或 GitLab 任务，在「AI 摘要」启用开关并选择接入。旧任务和新任务默认关闭摘要。开启后，符合条件的首次观测和后续 Release 事件都可生成摘要。事件详情会显示摘要、模型、时间、错误及输入是否截断。

可在同一接入的「备用摘要模型」中选择模型。输入框会建议列表中以 `:free` 或 `/free` 结尾的其他模型，也可手动填写不同的 ID。留空关闭自动切换。名称仅供筛选，实际费用和数据处理方式以接入方为准。「测试模型」只测试主模型。

主模型发生暂时性故障且仍有等待时间时，Worker 将同一份正文重新排队，最多调用备用模型一次。两次请求共用事件等待上限，每次仍受接入的请求超时限制。认证、参数错误或服务端要求等待时，直接按原配置投递。飞书可显示摘要失败、跳过或取消提示，详细诊断保留在事件中。

正式检查产生符合条件的 Release 事件时会安排摘要，列表返回有效 304 也可触发。首轮仅为选中的当前 Release 生成摘要。缓存只有摘录时，按该事件的 GitHub Release ID 或 GitLab tag 补取正文。连接测试和无新事件的检查不会安排摘要。GitHub 的「通知中显示 Release notes」独立控制原文摘录。

摘要在 Worker 后台单并发处理，等待期限从发现事件开始计算。GitHub 正文补取遇到限流时，在现有摘要期限内等待额度，已经取得正文的摘要可继续。期限内完成且尚未回退或取消的结果可正常保存。超时、失败或接入停用后按原配置继续通知。各通道共用保存的内容，迟到结果、投递重试和补发都不会再次生成摘要。

LLM 接入仍被未删除任务引用时受删除保护，包括暂停或关闭摘要的任务。删除仅被已删除任务引用的接入会解除这些绑定，历史摘要和投递继续保留。 [管理 API 和模型联调示例](docs/API.md#github-与-gitlab-release-notes-摘要)

### GitLab API

选择「GitLab」，填写实例地址和项目。GitLab.com 任务可使用 `https://gitlab.com/api/v4` 或将实例地址留空。自建实例可填写 `https://gitlab.example.org/forge` 或 `https://gitlab.example.org/forge/api/v4`，路径前缀 `/forge` 会保留。项目填写数字 ID，例如 `12345`，或完整路径 `group/subgroup/project`。分支和项目路径使用原始文本，应用负责 URL 编码。搬迁或更名后请填写当前路径或使用项目 ID。 [GitLab REST API](https://docs.gitlab.com/api/rest/)

公开项目可以不选 Token 凭据。认证访问时，选择保存的「API Token」凭据。应用使用 `PRIVATE-TOKEN` 请求头。自建实例使用私有 CA 时，可通过 worker 的 `SSL_CERT_FILE` 设置可信 CA 文件。 [GitLab API 认证](https://docs.gitlab.com/api/rest/authentication/)

GitLab Release 以 `released_at` 到达为发布条件。未来发布会在后续检查重新评估，即使 API 返回 304。可分别设置「GitLab Release 包含模式」和「GitLab Release 排除模式」，对 `tag_name` 使用区分大小写的 glob，排除优先。留空时接受所有已到期的标签名。若项目的 RC 标签包含 `-rc`，可使用 `*-rc*` 排除这些标签。 [GitLab Releases API](https://docs.gitlab.com/api/releases/)

GitLab Release 可使用与 GitHub 相同的「发布告警强调」和「AI 摘要」，两项默认关闭。强调模式使用完整的 `description`，词库按任务编辑，忽略大小写，标题按最高级别着色并最多显示两个标签。飞书／Lark 和 Telegram 都会展示发布说明摘录。

### 通用 Git

选择「通用 Git」并填写远程地址。可监控 GitHub、GitLab 或其他支持的 Git 仓库，以系统 `git ls-remote` 读取引用。只勾选 Commit、Tag 或两者。 [Git ls-remote](https://git-scm.com/docs/git-ls-remote)

- HTTPS 例如 `https://git.example.org/group/project.git`。公开仓库选择「匿名 HTTPS」。认证访问选择「HTTPS 账号密码或 Token」，并选择一条「通用账号密码」凭据。上游要求使用 Token 时，可在密码字段填入其允许的 Token。旧的用户名和 Token 引用继续可用。 [Git 凭证](https://git-scm.com/docs/gitcredentials)
- SSH 例如 `git@git.example.org:group/project.git` 或 `ssh://git@git.example.org:2222/group/project.git`。预先核对服务器主机密钥，将验证过的主机密钥写入 worker 用户的 `~/.ssh/known_hosts`。非默认端口的条目使用 `[git.example.org]:2222`。远程地址需写明主机以及所需的用户、端口。
- 选择「SSH 密钥」时，选择保存的 SSH 私钥凭据。旧的密钥文件路径引用继续可用。需要口令的私钥可加载到 SSH agent，选择「SSH agent」，并让 worker 继承 `SSH_AUTH_SOCK`。SSH 使用非交互模式及当前用户的默认信任文件，依赖 SSH 配置别名的仓库应改填完整地址。

Git 引用提供分支或标签和对象 ID。Git 模式的提交说明、作者、上游提交时间与网页详情链接保持空值，事件仍记录仓库地址和系统发现时间。附注标签按解引用后的最终目标比较，同时保留原始对象 ID。

### 官网网页与 HTTP 下载目录

选择「官网页面正则」或「HTTP 下载目录」，填写 HTTP(S) 地址、版本提取正则及规则。正则的命名捕获组 `(?P<version>...)` 必填。官网匹配静态 HTML 或纯文本，可用 `(?P<url>...)` 捕获链接，省略时使用源页面。目录使用 HTML 链接的解码后末段名称进行匹配，目录末尾斜杠、查询和片段不参与匹配。实际关联链接保留查询，去掉片段。相对链接基于最终响应地址解析。

版本身份默认只移除首尾空白，可勾选去掉单个 `v` 或 `V`。`1.0`、`1.0.0` 和 `1.0+vendor` 各自保留。版本包含及排除模式以规范化后的版本作为输入，目录条目包含及排除模式以解码后的文件名或目录名作为输入。两者使用区分大小写的 glob，排除优先。预发布由项目的命名规则筛选，例如用 `*rc*` 排除含 `rc` 的版本。

| 结果策略 | 用法 |
| --- | --- |
| `single` | 网页默认。归并后只允许一个版本，多个版本报歧义。后续与上次成功选中的版本比较，回退也记录变化。 |
| `max` | 按 PEP 440 选出最大版本，`1.10` 大于 `1.9`。遇到不可解析版本或最大值相等且身份不同会报错。后续按选中版本比较。 |
| `all` | 目录默认。记录此前未观测过的版本，包括后来出现的旧维护分支版本。条目移除、同版本重新出现、链接顺序变化或补充安装包不会再次通知。 |

零匹配或没有有效版本捕获时记录采集错误并保留旧状态。有效捕获全部被过滤时显示「无符合条件版本」。首轮 `single` 和 `max` 可完成空基线，有旧值时保留旧值。`all` 可成功观察空集并保留历史集合。修改 URL、正则、规范化、筛选或策略后，已处理过的检测项按新范围静默建立基线。名称、周期和通道的调整保留基线。逐规则条件缓存可以复用有效解析结果，读取或提取失败保留最近有效状态。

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

给后台和 worker 配置同一个凭据加密密钥后启动服务。在「通知通道」新增通用 Webhook，填入 `http://127.0.0.1:9000/release-sentinel`。保存后选中该通道，执行「发送测试通知（加入队列）」。接收器应看到 `event_type` 为 `test` 的 JSON，「投递记录」应显示 HTTP 204 和「已送达」。

Webhook 以实际 HTTP POST 发送 JSON，任意 HTTP 2xx 均视为成功。更新消息包含 `event_id`、任务名、仓库、检测类型、事件类型、适用的旧值和新值、详情链接、发现时间以及可获取的上游时间。GitLab 和通用 Git 事件另含 `source`，值分别为 `gitlab` 和 `git`。地址配置有误时，投递会记录配置错误。修复同一目标的配置后，可在「投递记录」选中失败记录执行「排队补发失败的通知」。

## 通知和运维

### 凭据

在后台打开「凭据 → 增加」，填写名称并选择类型。API Token 填实际 Token，SSH 密钥粘贴完整私钥，通用账号密码填写用户名和密码或 Token。任务按名称选用已保存的凭据。管理员打开编辑页时可直接看到实际值，修改后保存即可。清空必填字段会提示补齐。绑定中的凭据无法直接删除。

部署时，Web 进程和 worker 共用同一个 `SENTINEL_CREDENTIAL_KEY`，数据库中的配置值使用该密钥加密。首次部署可用 `python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'` 生成服务密钥。将密钥与数据库分开保存和备份，重启沿用相同的密钥。任务 JSON 继续保存凭据标识。旧配置暂时沿用兼容读取，编辑页能可靠读取时会显示实际值，无法读取时会提示补填。保存直接配置后解除相应旧引用。

### 通道

Webhook URL、飞书签名密钥、Telegram Bot Token、钉钉 AppSecret 和 Bark Device Key 直接加密保存在各自的通道记录中，并在管理员编辑页回显实际值。清空飞书签名密钥会停用签名，清空 Telegram 话题 ID 会使用默认话题。历史通道仍可兼容读取旧配置。在表单保存后，当前类型会使用填写的值。

| 通道 | 配置 |
| --- | --- |
| 通用 Webhook | 在「Webhook URL」填写实际 HTTP 或 HTTPS 地址。接收任意 HTTP 2xx 时视为成功。 |
| 飞书／Lark | 填写机器人的 Webhook URL。机器人启用签名时，填写「签名密钥」。可填固定前缀以满足机器人关键词要求。每次尝试生成新的签名，平台业务状态成功后才标记送达。 |
| Telegram | 填写实际 Bot Token 和聊天 ID。聊天 ID 可填写数字形式，例如 `-1001234567890`，或支持的 `@username`。论坛话题可填写正整数话题 ID。通过 Bot API `sendMessage` 发送纯文本，按响应中的 `ok` 判断成功。 |
| DingTalk | 使用企业机器人的应用凭证和群会话 ID 发送原生互动卡片，模板使用 `StandardCard`。可为应用认证和卡片发送指定同一个代理。 |
| Bark | 填写设备注册所在的 Bark Server URL 和 Device Key。可设置分组、优先级、铃声、图标和代理。 |

同一任务可绑定多个通道。飞书／Lark 发送消息卡片，Telegram 发送文本消息。GitHub 或 GitLab 的 Release 有发布说明时，两种通道都可显示「Release notes」，超过 256 个字符时显示开头 256 个字符并加 `…`。通知保留可点击的发布详情链接。 [飞书自定义机器人](https://open.feishu.cn/document/client-docs/bot-v3/add-custom-bot) · [Lark 自定义机器人](https://open.larksuite.com/document/client-docs/bot-v3/add-custom-bot) · [Telegram sendMessage](https://core.telegram.org/bots/api#sendmessage)

在「通知通道」列表选中一条已启用的通道，执行「设为全局默认通知通道」。选中当前默认通道并执行「取消所选通道的默认设置」即可清除。停用默认通道也会清除此设置。需要再次使用时，可在重新启用后手动设为默认。

管理员可在监控任务和通知通道的详情页点击「删除」，也可以从列表批量删除。确认页会列出受影响的记录。常规删除会保护已有事件的任务，以及仍有任务绑定或投递记录的通道。删除无引用的默认通道后，全局默认为空。

有任务、事件和投递删除权限的管理员可在任务受保护时点击「强制删除」。确认页会列出任务和关联记录数量。确认后同时删除所选任务及其检测项、观测记录、事件和事件投递。队列记录保留执行历史。

检测项、事件和投递记录也可在列表批量删除。确认页会列出引用和保护原因。删除检测项会清理它的观测基线，已有事件的检测项会保留。仍关联投递的事件、待投递或等待重试的投递，以及正在进行的故障周期记录会保留。

全局默认只用于首次打开新建任务表单时的预选。用户可改选、添加同类型的其他通道或清空。编辑已有任务时，显示它自己保存的通道及其停用状态。保存空选择后，任务继续检测并保存事件，后续事件不生成通知投递。导入 JSON 使用显式通道列表，空数组继续表示不发送通知。修改全局默认或任务选择只影响后续配置或投递，已有投递按原通道记录处理。

「测试连接／提取预览」读取数据源，保持基线和通知记录独立。「发送测试通知」会通过 worker 向所选通道发出一条明确标为测试的消息。管理员可以显式测试停用通道，通道仍处于停用状态。

网络错误、超时、HTTP 408、429 和 5xx 最多自动重试三次，分别在失败后 1、5、15 分钟安排下一次尝试。有效且更晚的 `Retry-After` 或 Telegram `retry_after` 优先。共享机器人或通知目标进入冷却后，该目标的其他投递也延期。一个通道失败不影响其他通道。人工补发启动新一轮尝试，并记录时间和次数。请求超时或 worker 在发送后异常退出可能导致重复，接收端可使用 `event_id` 去重。

停用通道会保留已有队列，恢复启用后继续投递。存在待投递或重试记录时，修改通道类型或替换目标地址须等待队列处理完成。目标修改后，旧目标的历史失败记录无法再补发。换群时可新建通道并调整任务绑定。

#### 钉钉企业机器人

1. 在钉钉开发者后台创建企业内部应用。在应用凭证页复制 Client ID（AppKey）和 Client Secret（AppSecret）。为应用启用并发布机器人能力，开通普通版互动卡片接口要求的权限，将企业机器人加入目标群。 [创建机器人应用](https://open-dingtalk.github.io/developerpedia/docs/explore/tutorials/stream/bot/go/create-bot/) · [普通版卡片接口与权限](https://open.dingtalk.com/document/group/robots-send-interactive-cards)
2. 取得企业机器人的 Robot Code。钉钉开发者教程中的企业机器人使用应用的 Client ID 作为 Robot Code。获取目标群的 `openConversationId`，新建群可从创建群会话接口读取，既有群可从选择会话接口读取。 [企业机器人群发示例](https://open-dingtalk.github.io/developerpedia/docs/explore/tutorials/stream/bot/go/send-streaming-card/) · [企业机器人群聊接入](https://dingtalk.apifox.cn/doc-3550098)
3. 在「通知管理 → 通知通道」新增 `DingTalk`，填入应用凭证、Robot Code、群会话 ID 和 `StandardCard`。如需代理，在「网络」选中一个已配置的代理。留空时沿用 Worker 的默认通知网络。备注可留空。普通自定义机器人的 Webhook URL 无法用于此接口。
4. 保存通道，选中它并执行「发送测试通知」。从队列记录查看执行结果，并在目标群确认卡片显示。钉钉返回的受理结果和请求标识可用于定位投递，客户端最终是否显示需到群里确认。

钉钉普通版接口 `POST /v1.0/im/v1.0/robot/interactiveCards/send` 使用内置 `StandardCard`，卡片布局和动态内容由 Release Sentinel 生成。自定义发布模板需要钉钉的高级卡片 API。本通道支持企业机器人群聊，单聊、互动回调及编辑已发送卡片超出当前支持范围。 [钉钉机器人接口说明](https://dingtalk.apifox.cn/doc-3549982)

Worker 缓存同一应用凭证和代理路线取得的 Token，过期或被平台拒绝后重新获取。同一条队列投递在重试时沿用同一个 `cardBizId`。钉钉接口的受理结果无法核实客户端最终显示，也无法保证外部严格只展示一次。 [企业应用 Token](https://open.dingtalk.com/document/development/obtain-the-access-token-of-an-internal-app.md)

卡片把事件标题填入 `header.title.text`，把事件类型、数据源、版本变化、发现时间和发布时间填入 `contents` 的文字组件。有 AI 摘要或已配置的原文摘录时，追加对应的文字组件。有效详情地址作为「查看发布详情」按钮的跳转值，缺少地址时省略按钮。以下为 `cardData` 内的布局数据，该字段在钉钉接口中以 JSON 字符串发送。

```json
{
  "config": {"autoLayout": true, "enableForward": true},
  "header": {"title": {"type": "text", "text": "Bitcoin Core · v30.0"}},
  "contents": [
    {"type": "text", "id": "event", "text": "类型：正式发布\n来源：Github · release\n变化：v29.2 → v30.0"},
    {"type": "action", "id": "details", "actions": [{
      "type": "button", "id": "details_button", "status": "primary", "actionType": "openLink",
      "label": {"type": "text", "id": "details_label", "text": "查看发布详情"},
      "url": {"all": "https://github.com/bitcoin/bitcoin/releases/tag/v30.0"}
    }]}
  ]
}
```

#### Bark iOS 推送

1. 在 iOS Bark App 中查看对应服务器生成的 Device Key。使用默认服务时将 Server URL 保持为 `https://api.day.app`。使用自建服务时，先在 App 添加该服务器并取得它的 Device Key，再在通道填写相同服务的基础 URL，例如 `https://bark.example.com`。Worker 会在基础地址后追加 `/push`。 [Bark Server 部署](https://github.com/Finb/bark-server#installation) · [Bark Push API V2](https://github.com/Finb/bark-server/blob/master/docs/API_V2.md)
2. 新建 `Bark` 通道，在「基本连接」填写 Server URL、Device Key。在「通知选项」可改分组和优先级，默认分别是 `Release Sentinel` 和 `active`。其他级别为 `timeSensitive`、`passive`、`critical`。铃声和图标 URL 可留空。在「网络」可以为 worker 指定代理。每台设备分别建一条通道，再在任务中多选绑定。
3. 选中通道并执行「发送测试通知」，查看投递结果和手机上的推送。点按测试推送可打开 Bark V2 文档。服务器受理只确认请求被接受。`critical` 提醒效果取决于设备的 iOS 通知权限和 Bark App 设置。

Bark 通知优先显示已有 AI 摘要，缺少摘要时使用事件描述及可用摘录。正文按移动通知预览长度截断，详情链接随点击动作发送。当前通道支持单设备的常规 V2 推送。设备注册在 Bark App 中完成，当前通道不提供批量设备和端到端加密配置。

### 角色

运行 `release-sentinel init_roles` 幂等创建角色组。普通后台账号需在 Django 用户管理中启用「职员状态」并手动分配组，初始化不会给现有账号自动分组。

| 角色 | 能力 |
| --- | --- |
| 超级管理员 | 配置任务、重建基线、导入导出、管理通道与凭据、发送测试通知和管理账号。 |
| Release Sentinel 运维操作员 | 查看运行信息、批量启停、排队正式检查或连接预览、人工补发。 |
| Release Sentinel 只读用户 | 查看任务、历史、运行概览、心跳和投递结果。 |

### 系统设置

「系统设置」包含代理管理、LLM 接入、访问凭据、API 管理、用户与权限、数据维护和系统信息。「系统信息」显示版本号、Commit ID 和打包发布时间。从源码运行时显示当前检出的提交及源码状态，打包时间标为未打包。

在「系统设置 → 数据维护」打开「日志清理」页签。默认永久保留，也可选择保留 7、30、90 天或输入自定义天数。保存后，worker 会自动分批清理超期的事件记录和已完成的投递记录。事件按发现时间计算，已送达、失败或已取消的投递按最后更新时间计算。待投递、重试、仍有关联的事件及进行中的故障周期记录继续保留。监控任务及检测基线继续用于后续检查。

#### 备份与还原

超级管理员可在「系统设置 → 数据维护 → 备份与还原」下载 `.rsbackup` 文件。导出时可多选代理、LLM 接入、访问凭据、通知通道和监控任务，默认全选。每项包含整类配置及已保存的认证信息，包括代理用户名和密码、LLM API Key、通知 Webhook URL、Bot Token、签名密钥、钉钉 AppSecret、Bark Device Key，以及监控任务的包仓库认证。文件使用独立密码加密。异机还原时使用相同的备份密码，已保存的秘密会按目标部署的 `SENTINEL_CREDENTIAL_KEY` 重新加密。

全选备份时，引用的代理、LLM 接入、访问凭据和通道会一并还原。若只导出部分配置，目标环境需要已有这些引用对应的别名。旧版 `.rsbackup` 仍可还原，旧文件缺少的代理和 LLM 接入可先在目标环境按原别名建好。旧环境变量配置会恢复引用关系，实际值由目标部署提供。

上传备份后，系统补齐缺失的配置并跳过相同的记录。遇到引用缺失、配置冲突或不同的全局默认通道时，整次还原停止。新增任务以暂停状态加入，可检查配置后手动启用。用户、管理 API Key、历史事件、投递、已观测对象和检测基线需要通过 SQLite 数据库备份保留。

### 故障告警与运行概览

在任务中勾选「运行故障告警」并设置连续失败阈值，默认 3 次。升级后该开关默认关闭。各检测项独立计数，到阈值产生一次故障事件；同一周期持续失败仅更新状态，首次正式成功时产生对应恢复。有效 304 和解析成功但筛选为空都属于成功。暂停、已有冷却造成的跳过以及测试连接和预览不会操作计数。关闭告警或结束监控范围时会取消失去意义的未完成告警投递，版本通知照常保留。

恢复只发给仍绑定、目标仍相同且已有本周期故障投递的通道。该通道的故障投递待处理或重试期间，恢复消息等待。其他通道继续处理。人工补发历史故障保留原发生时间和周期。

「运行概览」展示任务与投递计数、worker 心跳、最近事件和需要关注的异常。点击状态卡片可打开对应筛选列表。

### 配置导入和导出

超级管理员可从任务列表导出所选任务的 JSON，或通过「导入任务配置」上传或粘贴 JSON。先预览，确认后服务端重新校验整个批次并在同一事务内新增。导入任务均暂停，无基线。重复 UUID、缺失别名或不合法项会拒绝整批。每份配置最多 100 个任务及 512 KiB。

`proxy` 是启用代理的稳定别名，直连为 `null`。旧格式省略该字段时按直连处理。代理不存在或已停用时，导入预览会报错。任务 JSON 不包含代理密码。

启用摘要的 GitHub 或 GitLab Release 任务可包含 `"release_summary":{"enabled":true,"provider":"release-summary"}`。目标部署需先配置同别名的 LLM 接入。导出保留开关和接入选择，模型 Key 由接入单独管理。旧格式省略该字段时摘要保持关闭。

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
      "proxy": null,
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
- Tag 记录新增名称及目标对象 ID，同名标签的目标变化单独记录。包含和排除各接受多个区分大小写的 glob 模式，排除优先。留空可监控所有标签。
- 各检测项分别保存基线、最近有效观测和错误。取消勾选保留历史和基线，重新勾选同一规则时继续比较。修改匹配规则、切换仓库或来源会重建对应基线。暂停后恢复、改名、调整周期、调整 GitHub Release 页数或变更通知绑定保留基线。在「检测项」列表可手动重建所选范围的基线。
- GitHub Release 读完任务设置的页数或遇到末页时，该轮扫描成功。GitHub Tag 和 GitLab Release、Tag 仍按完整列表扫描，每页最多 100 条，默认最多扫描 100 页。完整列表到达上限时若仍有下一页，或扫描范围内任一页请求失败，检测会记录错误并保留上一次基线。有效空列表可建立空基线。
- HTTP 来源按请求和页保存上游实际提供的 ETag、Last-Modified、有效解析结果及分页信息。重启后可继续发送条件请求。GitLab 限流按实例延期，其他来源可继续执行。GitHub REST API 固定为 `2026-03-10`。 [API 版本](https://docs.github.com/en/rest/about-the-rest-api/api-versions) · [GitHub 请求最佳实践](https://docs.github.com/en/rest/using-the-rest-api/best-practices-for-using-the-rest-api)

## 环境设置

环境变量由启动进程的 shell 或服务管理器提供。

| 变量 | 默认值 | 用途 |
| --- | --- | --- |
| `SENTINEL_DB_PATH` | 当前目录的 `db.sqlite3` | SQLite 文件。跨终端启动时可指定同一个绝对路径。 |
| `SENTINEL_DEBUG` | `1` | 本地开发调试模式。 |
| `SENTINEL_SECRET_KEY` | 开发用内置值 | 设置 `SENTINEL_DEBUG=0` 时必填。 |
| `SENTINEL_ALLOWED_HOSTS` | `127.0.0.1,localhost,[::1]` | 允许的 Django 主机名，以逗号分隔。 |
| `SENTINEL_CSRF_TRUSTED_ORIGINS` | 空 | HTTPS 在反向代理终止时允许提交表单的浏览器端来源，以逗号分隔。填写带协议的来源，例如 `https://release-sentinel.example.com`，自定义端口也要包含在内。 |
| `SENTINEL_GITHUB_MAX_PAGES` | `100` | GitHub Tag 完整扫描的页数上限。 |
| `SENTINEL_GITHUB_MIN_REQUEST_INTERVAL` | `1.0` | GitHub 请求的全局最小间隔，单位为秒。 |
| `SENTINEL_GITHUB_ANONYMOUS_EGRESS_IPS` | `{}` | 匿名出口 IP 的 JSON 配置，例如 `{"direct":"203.0.113.10","proxy:release-egress":"203.0.113.11"}`。省略的路由共用默认匿名额度组。 |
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
| `SENTINEL_REGISTRY_TIMEOUT` | `15.0` | 镜像和包仓库元数据的单请求超时，单位为秒。 |
| `SENTINEL_REGISTRY_MAX_BYTES` | `33554432` | 单个仓库元数据响应解压后正文上限，单位为字节。 |
| `SENTINEL_REGISTRY_MAX_PAGES` | `100` | 完整扫描 Docker Hub Tag 时的页数上限。 |
| `SENTINEL_WEBHOOK_TIMEOUT` | `10.0` | Webhook 请求的 HTTPX 超时，单位为秒。 |
| `SENTINEL_WORKER_POLL_INTERVAL` | `5.0` | 每次 worker 循环结束后的等待时间，单位为秒。 |
| `SENTINEL_WORKER_STALE_AFTER` | `300.0` | 运行概览将 worker 心跳标为过期的时间，单位为秒。 |
| `SENTINEL_WORKER_BATCH_SIZE` | `5` | 每轮最多执行的任务数。 |
| `SENTINEL_DELIVERY_BATCH_SIZE` | `20` | 每轮最多处理的投递数。 |

以上启动命令适用于本地开发及单机试用。正式部署需要生产级 WSGI 服务、TLS、静态文件服务及进程监管。 [路线图](docs/ROADMAP.md) · [验证状态](docs/STATUS.md)

## PyPI 发布

发布 workflow 支持版本标签和手动运行。配置 Trusted Publishing、查看构建产物和本地验证的方法见发布说明。 [PyPI 发布说明](docs/RELEASING.md)
