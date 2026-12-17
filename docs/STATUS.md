# 验证状态

## 钉钉互动卡片和 Bark 通知

2026-12-10 新增 `DingTalk` 群聊互动卡片和 `Bark` iOS 单设备推送。两种通道共用通知管理、任务绑定、默认通道、投递队列、故障与恢复和测试通知。钉钉普通版使用平台固定的 `StandardCard`，Release Sentinel 生成卡片布局。客户端显示需要用真实群聊和 iOS 设备确认。

隔离 SQLite 验证 `monitoring.0017_dingtalk_bark_channels` 保留旧通道、事件及待投递和待重试记录的目标与 JSON 快照。备份模块的 7 项定向测试通过，覆盖两种通道换服务密钥还原、保留任务绑定、代理引用和旧备份格式。

Worker 流程使用本地模拟接口。一个正式发布事件生成五条独立投递，分别发给钉钉、Bark、Telegram 和两个 Lark 通道。钉钉获取 Token 和发送卡片共用通道代理，模拟 503 后沿用同一 `cardBizId` 及事件内容重试，其余通道照常完成。测试同时覆盖停用代理、待投递目标保护和手动测试通知无正式版本事件。 [通道配置](../README.md#通道) · [管理 API](API.md#创建并引用通知通道)

95 项定向测试通过，覆盖发送协议、后台表单、管理 API、任务配置、现有投递与重试、故障与恢复、迁移及备份还原。验证使用本地模拟接口，钉钉企业应用授权、群聊卡片展示及 Bark 的 iOS 提醒效果待真实联调。

## 首次观测通知与后台列表刷新

2026-12-01 完成单值检测项的首次观测通知。新任务默认开启，旧任务关闭，旧检测项的首次资格在 `monitoring.0015_initial_observation` 中结束。隔离 SQLite 升级验证覆盖已初始化和尚未成功检查的旧任务，保留基线、条件缓存、事件 UUID、通道绑定、队列和待重试投递。

79 项定向测试通过，覆盖 GitHub Latest、GitLab 发布时间、分页失败、条件缓存、首次空结果、停用与重建基线、不同检测模式、摘要复用及失败回退、管理 API、后台和配置导入导出。Django 系统检查与迁移一致性检查通过。测试使用模拟接口。

Chrome 检查了 14 个后台列表。代理、用户组和队列记录页实际点击刷新后发出同地址 GET，保留搜索、筛选、排序、分页及批次条件。代理页读取到了数据库中的更新，临时勾选和未提交搜索已清除，排队、检测、事件及投递数据无变化。桌面及 390px 视口中按钮均位于筛选左侧。浏览器也验证了首次通知开关在 GitHub Release 和 npm dist-tag 表单显示并默认勾选，在集合模式隐藏。新列表模板已确认打入 wheel。

## 镜像和包仓库数据源

2026-11-26 新增 Docker Hub、PyPI、npm 和 Maven Central。四种来源沿用 Version 检测项。Docker Hub 可以发现新 Tag 或比较指定 Tag 的顶层摘要。npm 可以发现新版本或比较 dist-tag 的实际指向。PyPI 和 Maven Central 按符合规则的版本集合检测新增。

### 迁移和定向验证

在隔离 SQLite 中从 `monitoring.0009_proxy_configuration` 升级到 `0010_registry_sources`。验证保留原任务、检测项、观测对象、基线、队列时间、连接预览、条件缓存、事件 UUID、通知绑定及已发送、待发和待重试投递。63 项定向用例和相关回归通过，Django 检查和迁移一致性检查通过。

- Docker 适配测试覆盖认证挑战与令牌刷新、完整分页、失败时保留状态、条件请求、顶层摘要和限流。
- PyPI、npm 和 Maven 适配测试覆盖 PyPI 同版发行文件归并、撤回和预发布、npm scoped 路径、SemVer 和 dist-tag、Maven 命名空间及 SNAPSHOT 过滤。
- 流程与后台测试覆盖首次静默、空基线、指针回退、缓存和预览隔离、按来源校验及导入后暂停。普通任务 JSON 需补填 Docker PAT 或 npm Token，加密备份还原已保存的令牌。
- Chromium 验证四种来源新增、编辑、模式与认证切换及错误回显。公共表单值保留，Docker 和 npm 测试令牌加密入库，授权编辑时显示原值。
- wheel 和 sdist 均通过 `twine check`。在源码目录外安装 wheel，成功运行迁移、系统检查并打开包含四个来源的 Admin 新建页。

### 综合冒烟和外部联调

在临时 SQLite 上启动实际 Django Web 与 worker。六种检测配置经本地认证 HTTPS 代理访问受控仓库，其中 Docker Registry、令牌服务和后续分页均经过代理。六项首次检查静默建基线。通过后台排队预览，无正式状态或观测变动。更新样本后本地 Webhook 收到六条事件，重复检查未增加投递。随后 Docker 摘要和 npm dist-tag 回退，各追加一条投递。共收到八条本地 HTTP POST。

使用真实 `check_monitor --task-id` 验证经代理静默建立 npm dist-tag 基线和检测后续变更。已选代理返回 407 或停用时，worker 报错、保留基线，仍可直连的受控 Registry 未收到新增请求。

用生产采集入口执行匿名只读预览。Docker Hub `library/hello-world` Tag 和 `library/nginx:latest` 顶层摘要、PyPI `requests`、npm `lodash` 与 `@babel/core`、Maven Central `org.apache.commons:commons-lang3` 均成功。真实私有 Docker PAT、npm Token 和第三方兼容 Registry 尚未联调。认证和兼容 Registry 的代码路径使用本地样本验证。未下载发行文件，未调用真实通知通道。

## 第四阶段

2026-11-25 完成第四阶段实现和本地验收。通用 Webhook、飞书／Lark 和 Telegram 共用投递队列。新增凭据别名、运维和只读角色、持久化故障周期、运行概览，以及仅新增的任务配置 JSON 导入导出。

### 数据库升级

在隔离测试库从 `0003_web_version_sources` 升级到 `0004_operations`。验证保留原任务和检测项 ID、已观测对象、基线代次、连接结果与预览、排队状态、事件 UUID、通道绑定和已发送、待发送、待重试的通用 Webhook 投递。旧字段继续可用，两条同名任务及三个同名通道分别获得唯一配置 UUID 或通道别名。旧网页缓存继续发送条件请求并处理 304。已有失败计数未转换为告警，历史负载和待投递记录保持原样。

### 定向验证

在 Python 3.12.13、Django 5.2.19 和 HTTPX 0.28.1 下执行。Django 系统检查及 `makemigrations --check --dry-run` 均通过。测试模块使用 `sentinel.monitoring.tests` 前缀。

| 范围 | 测试模块 | 结果 |
| --- | --- | --- |
| 通知协议与队列 | `test_notifiers`、`test_delivery` | 9 项通过，覆盖签名重算、业务失败、限流、文本上限、通道隔离、重启、补发及恢复顺序。 |
| 权限与凭据 | `test_admin_operations`、`test_credentials` | 8 项通过，覆盖服务端权限、角色初始化、目标修改保护、凭据缺失和保留基线。 |
| 故障和恢复 | `test_health_alerts` | 5 项通过，覆盖阈值、周期去重、暂停、预览、冷却、空筛选及有效 304。 |
| 配置传输和升级 | `test_task_config_io`、`test_migration_operations` | 6 项通过，覆盖五类来源、无写入预览、原子导入、引用校验、旧数据和队列保留。 |
| 受影响的既有路径 | 后台、旧数据库升级、GitLab 304 发布、Git 认证、网页版本比较及投递事务相关定向用例 | 10 项通过。 |

### 综合冒烟和外部联调

启动实际 Django Web 和 worker。通过后台创建只引用环境变量名的凭据和三种通道，秘密仅配置在测试 worker。使用真实 HTTP GET 监控本地可控网页，首轮静默建基线。版本变化后创建三条独立投递，Telegram 模拟服务首次返回 429，通用 Webhook 和飞书／Lark 照常送达，Telegram 按调度重试成功。

使网页连续解析失败并达到默认阈值，只建立一个故障周期。源恢复后只生成一次恢复。飞书／Lark 模拟服务的故障消息先返回 503，重试成功后再收到该通道的恢复，其他两个通道期间正常投递。重复检查没有增加事件或投递。通过后台预览并确认导入一条配置，新增任务保持暂停和未初始化。三个事件共九条投递，本地模拟服务收到十一次真实 HTTP POST，其中两次为预设重试。冒烟仅通过测试注入将 Telegram 地址和重试间隔换成本地测试设置。

**本地协议与流程验证通过，真实通道待用户联调。** 本阶段未向真实飞书／Lark 或 Telegram 群聊发送消息。Worker 离线只显示心跳过期。发送超时可能导致外部重复接收。既有外部联调范围见下方各阶段记录。 [运行与升级说明](../README.md) · [路线图](ROADMAP.md)

## 第三阶段

2026-11-25 完成第三阶段实现和本地验收。官网静态页面和 HTTP 下载目录使用独立的 Version 检测类型，复用现有采集调度、历史和 Webhook。后台可为已保存的任务排队提取预览，包含暂停任务。预览与正式检测使用同一提取逻辑，预览结果和业务基线独立保存。

### 数据库升级

在隔离测试库用 `0002_monitoring_sources` 构造 GitHub、GitLab 和通用 Git 任务，再应用 `0003_web_version_sources`。任务和检测项 ID、规则、基线代次、观测记录、连接结果、排队状态、事件 UUID、通道及三种旧投递状态均保留。GitHub 和 GitLab 的旧缓存可直接发送条件请求并处理 304，未产生新事件或投递。另验证从最初迁移升级到当前版本时也能继续使用 GitHub 旧缓存。

### 定向验证

使用 Python 3.12.13、Django 5.2.19、HTTPX 0.28.1、`packaging` 26.4 和 `regex` 2026.11.24。可编辑安装、依赖检查、Django 系统检查、迁移一致性检查通过。以下测试模块使用 `sentinel.monitoring.tests` 前缀。

| 范围 | 模块 | 结果 |
| --- | --- | --- |
| 提取、版本身份及排序 | `test_web_versions` | 9 个通过，覆盖三个 README 样本、目录归并、各种空结果、PEP 440 歧义和实际正则超时。 |
| HTTP 和条件缓存 | `test_web_source` | 6 个通过，覆盖 200/304、缓存持久化与规则隔离、重定向、gzip 超限和总超时。 |
| 基线、事件和预览隔离 | `test_web_flow` | 4 个通过，覆盖 A → B → A、过滤空集、累计身份、快照及旧预览保护。 |
| 后台和增量迁移 | `test_admin_web`、`test_migration_web` | 4 个通过，覆盖配置校验、异步预览及第二阶段数据保留。 |
| 受影响的已支持来源 | `test_github`、`test_gitlab`、`test_checking`、`test_sources`、`test_git_flow`、`test_migration_sources`、旧后台定向用例 | 12 个通过，覆盖缓存、旧配置、GitLab 发布在 304 后到期以及原检测状态和通知语义。 |

### 综合冒烟和外部联调

用实际 Django Web 和 worker 进程，在后台创建两种任务。两个暂停任务通过真实本地 HTTP GET 完成预览，基线、观测对象、正式缓存和投递仍为空。启用后建立静默基线。受控网页版本变化、目录新增一个带两个安装包的版本，各生成一条事件。本地接收器收到两次真实 HTTP POST，均返回 204。随后两项均收到 304，没有重复事件。网页响应变为无法提取版本的 200 时保留原基线，恢复同一版本的 200 后没有产生虚假变化。网络记录只包含页面和索引读取。

用正式 HTTP 采集和 README 配置对 Bitcoin Core 公开索引执行了一次只读预览，匹配并选中 71 个版本目录。实际读取限于该索引页。其他真实官网、需认证的网页以及真实外部 Webhook 未联调。第一、第二阶段列出的远程认证验证范围沿用原记录。 [Bitcoin Core 下载索引](https://bitcoincore.org/bin/)

当前支持公开静态 HTML 或纯文本及单页目录。网页 HTTP 获取默认总超时 20 秒、最多五次重定向、解压后最大 2 MiB，候选及匹配默认各 5,000 个，提取预算默认 0.5 秒。历史仅覆盖实际观测到的版本。 [运行和配置示例](../README.md) · [路线图](ROADMAP.md)

## 第二阶段

2026-11-25 完成第二阶段实现和本地验收。GitLab API 支持 Commit、Release、Tag，自建实例可保留路径前缀。通用 Git 支持 HTTPS 和 SSH 的 Commit、Tag。两种来源复用现有检测状态、worker、历史和 Webhook。保存后的任务可独立排队连接测试。

### 数据库升级

在隔离测试数据库中用 `0001_initial` 构造旧版 GitHub 任务、三项已初始化检测、观测对象、历史事件、渠道绑定以及已发送、待发送和待重试投递，再应用 `0002_monitoring_sources`。升级保留原 ID、任务启停和周期、排队时间、基线代次、事件 UUID 和已有投递 JSON。改名后基线仍保留，原有三个 GitHub 缓存键在新代码中发送条件请求并成功处理模拟 304，事件和投递数量保持不变。

### 定向验证

使用 Python 3.12.13、Django 5.2.19、HTTPX 0.28.1、SQLite 3.54.0 和 Git 2.54.0。系统检查和迁移一致性检查均通过，可用 `release-sentinel check` 和 `release-sentinel makemigrations --check --dry-run` 复验。以下测试名称使用 `sentinel.monitoring.tests` 前缀。

| 范围 | 测试模块 | 结果 |
| --- | --- | --- |
| 旧库迁移与 GitHub 缓存复用 | `test_migration_sources` | 1 个通过。 |
| GitLab API | `test_gitlab` | 6 个通过，覆盖地址编码、凭证、分页、缓存及按实例限流。 |
| 通用 Git | `test_git_remote`、`test_git_flow` | 8 个通过，覆盖真实 bare 仓库引用读取、附注标签、凭证参数、错误、超时和状态保护。 |
| 后台配置 | `test_admin_sources` | 4 个通过，覆盖来源与凭证校验、通用 Git 拒绝 Release、连接测试排队和显示。 |
| 公共流程 | `test_sources` | 5 个通过，覆盖 GitLab 未来发布在 304 后到期、实例级延期、来源切换、旧结果保护和连接测试隔离。 |
| 第一阶段受影响路径 | `test_github`、`test_checking`、`test_admin`、`test_worker` 的限流及排队测试 | 17 个通过。 |

### 综合冒烟和外部联调

实际启动 Django Web 和独立 worker，使用 HTTP 登录后台并创建 GitLab 三选任务和通用 Git 两选任务。暂停状态下对两项任务完成排队连接测试，此时没有基线、事件或投递。恢复后建立五项基线。更新 GitLab 样本及临时 bare 仓库中的实际分支和附注标签，生成并送达五条独立事件。本地 HTTP 接收器对五次真实 POST 均返回 204。重复检查保持事件和投递数量，worker 停止后两种来源均通过单次检查。

GitLab 响应由 HTTPX MockTransport 提供，包含 200 和 304。通用 Git 仅在测试执行层把 HTTPS 地址替换成临时 bare 仓库，实际运行系统 `git ls-remote`。HTTPS 凭证传递及 SSH 参数另有受控测试。真实 GitLab.com、自建 GitLab、私有 Token、远程 Git HTTPS／SSH 认证及外部 Webhook 尚未联调。第一阶段私有 GitHub Token 和持续真实检测的验证范围沿用原记录。

当前仍用于 macOS 或 Linux 单机 SQLite 试用。GitLab 实例需提供 HTTPS，发布名筛选按任务设置的 glob 生效，分页仍有上限。通用 Git 仅读取引用，无法提供提交作者、说明、时间和网页详情链接。第三阶段为官网页面与下载目录。 [运行说明](../README.md) · [路线图](ROADMAP.md)

## 第一阶段（已验收）

2026-11-25 完成本地及单机试用验收。项目可编辑安装。数据库迁移、Django Admin、独立 worker 和单次检查命令均可运行。

### 已完成

- 一个 GitHub.com 任务可同时启用 Commit、Release 和 Tag。各检测项独立保存规则、基线、观测状态及错误。可按检测项重建基线，历史按基线代次保留。
- GitHub 请求使用固定 API 版本、逐页 SQLite 条件缓存和持久化限流时间。列表扫描完整后才比较。首次或重建基线时静默记录，后续变化分别写入事件。
- 后台可配置任务和通道、排队检查、查看状态和历史、查看 worker 心跳，以及排队测试消息或人工补发。worker 与单次检查命令共用数据库对应的文件锁。
- 有效观测、事件及待投递记录在同一事务提交。worker 逐通道发送 HTTP POST，可有限重试，重启后继续处理待投递记录。

### 实际验证

环境使用 Python 3.12.13、Django 5.2.19、HTTPX 0.28.1 和 SQLite 3.54.0。可编辑安装成功，Django 系统检查通过，模型与迁移一致。

| 验证范围 | 执行命令 | 结果 |
| --- | --- | --- |
| 检测、状态、并发配置保护与事务 | `release-sentinel test sentinel.monitoring.tests.test_checking` | 8 个通过。覆盖独立基线、空列表、变化、失败隔离、规则切换、请求排队保护和事务回滚。 |
| GitHub 条件缓存和采集 | `release-sentinel test sentinel.monitoring.tests.test_github` | 5 个通过。覆盖 200/304、持久化读取、无效缓存重新获取、分页和限流。 |
| 后台 | `release-sentinel test sentinel.monitoring.tests.test_admin` | 3 个通过。覆盖登录、多选、排队、选定项重置、通道测试和补发。 |
| 投递与执行器 | `release-sentinel test sentinel.monitoring.tests.test_delivery sentinel.monitoring.tests.test_worker` | 5 个通过。覆盖通道隔离、有限重试、重启恢复、批次处理和执行锁。 |

完整冒烟使用新建 SQLite、实际 Django Web 进程和独立 worker。执行迁移并创建管理员，通过 HTTP 登录后台、创建通知通道和三选任务、排队检查并建立三项静默基线。重启 worker 后三项均命中持久化缓存的模拟 304。GitHub 固定样本更新后产生三条事件，本地接收器收到三条更新和一条测试消息，四次真实 HTTP POST 均返回 204。重复检查保持事件和投递数量，退出后后台再次要求登录。单次检查命令在 worker 停止后可正常执行。

独立进程验证还确认同库的第二个 worker 和同步检查命令会被拒绝。强制终止原 worker 后，替换进程可获得执行锁、写入新心跳并正常处理 SIGTERM。另对公开仓库 `django/django` 的 `stable/5.2.x` 执行一次匿名只读 GitHub 请求，实际编码的分支路径返回 HTTP 200。

### 联调和已知限制

- 私有仓库 Token、真实 GitHub 持续检测链路以及外部 Webhook 尚未联调。完整冒烟的 GitHub 响应来自 HTTPX MockTransport。
- 支持 macOS 或 Linux 上的单机 SQLite 和单执行器。Release、Tag 每项默认最多扫描 100 页，只有完整扫描才推进比较状态。历史覆盖监控期间实际观测到的更新。
- 接收端在超时或进程中断后可能收到重复请求，可使用 `event_id` 去重。凭证和敏感地址通过 worker 环境变量提供。

正式部署和安装包列在后续阶段。 [运行说明](../README.md) · [路线图](ROADMAP.md)
