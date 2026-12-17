# Release Sentinel 管理 API

在「系统设置 → API 管理」为实际调用用户创建 Key。完整值只在创建成功页显示，数据库保存用于校验的哈希。遗失完整值时，创建新 Key 并更新调用方，再删除旧 Key。一个用户可有多把 Key，可独立停用、设置到期时间，或由超级管理员在详情页和列表中确认删除。删除或停用后，该 Key 的后续请求返回 `401`。所属用户停用也会使其 Key 立即失效。从 API 管理可打开 `/api/v1/openapi.json` 查看 OpenAPI 文档。

请求使用 `Authorization: Bearer <API_KEY>`。Key 沿用所属用户的 Django 权限。任务查看、新建、编辑和删除分别需要 `view_monitortask`、`add_monitortask`、`change_monitortask`、`delete_monitortask`。启停、立即检查、连接测试和通过写入配置启用任务需要 `operate_monitortask`。请给 Agent 所属用户分配所需的最小权限。

## 任务配置

所有任务写入入口共用同一结构。新建需提供 `name`、`source`、`target` 和 `detections`。可选字段为 `config_id`、`software_group`、`enabled`、`interval_minutes`、`notify_on_first_check`、`failure_alerts_enabled`、`failure_threshold`、`channels`、`proxy` 和 `release_summary`。任务详情添加 `id` 和只读的 `runtime`，包括检查时间、连接状态、错误及预览。`release_summary` 的别名引用及局部更新规则见 [GitHub 与 GitLab Release Notes 摘要](#github-与-gitlab-release-notes-摘要)。

- 单条创建可省略 `config_id`，由服务端生成。批量新增更新须为每项提供稳定的 UUID。一个仓库可用不同 UUID 创建多个任务。保存 UUID 并在重试时复用。
- 新建默认暂停。新建省略 `channels` 会绑定全局默认通道，`[]` 表示不发通知。通道列表提供时整体替换，元素为通道别名。可用 `proxy: null` 切回直连，或提供代理别名。共享凭据也按别名引用。
- `notify_on_first_check` 为布尔值，列表、详情及任务配置导出均返回该字段。单条创建、upsert 新建和配置导入新建时省略为 `true`。PATCH 和 upsert 更新省略时保留原值。显式 `false` 让首轮静默建基线，旧任务升级后为 `false`。仅保存或预检查配置时不会排队或通知。
- 更新省略的字段保持原值。相同数据源的 `target` 按字段合并，切换数据源时提交新 `target` 和 `detections`。提供 `detections` 时整体替换。可选目标字符串以空字符串清空。未知字段返回位置和错误。
- Docker Hub 和 npm 的 `target.registry_token`、共享凭据及通道的秘密字段可写。读取接口返回配置及关联标识。

| `source` | `target` 主要字段 | `detections` 主要字段 |
| --- | --- | --- |
| `github` | `owner`、`repo`、可选 `token_credential` | `commit.branch`，`release.scan_pages`、`release.include_prereleases`、`release.include`／`exclude`、`release.notify_release_title`、`release.notify_release_notes`、`release.emphasis_enabled`、`release.emphasis_keywords`，`tag.include`／`exclude` |
| `gitlab` | `gitlab_project`，可选 `gitlab_api_url`、`token_credential` | `commit.branch`，`release.include`／`exclude`、`release.emphasis_enabled`、`release.emphasis_keywords`，`tag.include`／`exclude` |
| `git` | `git_remote_url`、`git_auth`，按方式引用 `git_username_credential`、`token_credential` 或 `ssh_key_credential` | `commit.branch`，`tag.include`／`exclude` |
| `web` | `web_url` | `version.pattern`、`strategy`、`strip_v`、`include`、`exclude` |
| `directory` | `web_url` | 官网版本规则以及 `version.entry_type`、`entry_include`、`entry_exclude` |
| `docker` | `registry_target`，可选 `registry_auth`、`registry_username`、`registry_token` | `version.mode` 为 `new` 或 `digest`，可用 `tag`、`include`、`exclude` |
| `pypi` | `registry_target` | `version` 的 `include`、`exclude`、`include_prereleases`、`include_yanked` |
| `npm` | `registry_target`，可选 `registry_url`、`registry_auth`、`registry_token` | `version.mode` 为 `new` 或 `dist_tag`，可用 `tag`、`include`、`exclude`、`include_prereleases` |
| `maven` | `maven_group` 和 `registry_target` | `version` 的 `include`、`exclude` |

官网和下载目录的版本正则需要命名组 `(?P<version>...)`。通用 Git 的 `git_auth` 支持 `anonymous`、`https_token`、`ssh_agent`、`ssh_key`。检查具体字段及类型时可参照 OpenAPI。

首次观测适用于所有来源。每个检测项首次完整检查成功时，按照既有规则过滤，从符合条件的对象中选出一个当前值生成 `initial_observation`，其余符合条件的对象一并纳入基线。没有可选值时静默建基线。后续发现新版本或 Tag 仍按普通新增事件记录。已结束首次处理的检测项不会因 PATCH、upsert、重启或重建基线补发。

- `include`、`exclude`、`entry_include`、`entry_exclude` 可传单个 glob 字符串或字符串数组。每个字段最多 20 条，每条 1 至 255 个字符，不接受空白项、换行和 NUL。空字符串或空数组清空规则。单条规则返回字符串，多条返回数组。多个模式任一命中即可，区分大小写，排除优先。例如 `{"release":{"include":["v*","stable-*"],"exclude":["*-rc*","*-beta*","*nightly*"]}}` 可作为 `detections`。任务 JSON 使用相同格式。
- GitHub Release 的 `scan_pages` 为 1 至 10 的整数，默认 3，每页最多 100 条。旧任务保存的更大页数按 10 读取和执行。带 Token 的任务通过 GraphQL 按 Release 创建时间倒序获取，匿名任务采用 REST 返回顺序。首次通知正式版时优先使用扫描范围内符合规则的 GitHub Latest。`include`、`exclude` 匹配 Release 的 `tag_name`，接受区分大小写的 glob，排除优先。
- Git 仓库的 Tag、官网或下载目录 `all` 和 PyPI 按 PEP 440 比较。Git Tag 的首次事件 `new_value` 为完整标签名。Docker Hub `new` 同样比较版本号，并识别 `1.2.3-alpine` 之类的镜像变体。版本相同时，Docker Hub 优先选择版本段更完整的 Tag，再优先选择无变体后缀的 Tag。`latest` 和 `stable` 等别名仍随其他符合筛选的标签纳入基线。
- npm `new` 按 SemVer 比较，构建元数据不影响优先级。Maven 优先选择符合筛选的仓库元数据 `release` 或 `latest`，都不可用时选择最高的可比较版本。分支 Commit、官网或目录 `single`／`max`、Docker Hub `digest` 和 npm `dist_tag` 使用各自检测到的当前值。

### GitHub 与 GitLab Release 告警强调模式

`detections.release.emphasis_enabled` 默认为 `false`。开启后按完整 Release Notes 不区分大小写判级，独立于摘录和 AI 摘要。事件详情携带 `details.release_emphasis`，例如 `{"severity":"red","labels":["强制升级"]}`。按最高命中级别使用 `red`、`orange` 或 `blue`，标签最多两个。

`detections.release.emphasis_keywords` 接受按标签分组的字符串数组。不传此字段时保留现有覆盖，传 `{}` 恢复全部默认值。传入对象时整体替换覆盖，省略的组使用默认词库，空数组停用该组。例如 `{"mandatory_upgrade":["mandatory upgrade","必须升级"]}`。可配置组为 `mandatory_upgrade`、`mainnet_hardfork`、`consensus_failure`、`funds_risk`、`unauthenticated_rce`、`critical_vulnerability`、`network_upgrade`、`security_update`、`breaking_change`。`critical_vulnerability` 中保留 `CVSS` 会匹配明确的 9.0 至 10.0 分值，`security_update` 中的 `CVE` 匹配完整漏洞编号。

## 单条操作

示例使用 Bash 或 zsh、curl 和 jq。先设置地址并读入 Key，`api` 封装下列示例的认证和 JSON 参数。

```bash
BASE=http://127.0.0.1:8000/api/v1
read -rs RS_API_KEY
api() {
  curl -sS --fail-with-body -H "Authorization: Bearer $RS_API_KEY" \
    -H "Content-Type: application/json" "$@"
}

api "$BASE/tasks/?source=github&page=1&page_size=20"
created=$(api -X POST "$BASE/tasks/" -d '{
  "name":"项目版本",
  "source":"github",
  "target":{"owner":"example","repo":"project"},
  "detections":{"release":{"notify_release_title":true}},
  "notify_on_first_check":true,
  "channels":[]
}')
task_id=$(printf '%s' "$created" | jq -er '.id')
api -X PATCH "$BASE/tasks/$task_id/" -d '{"interval_minutes":30,"notify_on_first_check":false}'
api "$BASE/tasks/$task_id/"
```

需要删除刚创建的任务时执行 `api -X DELETE "$BASE/tasks/$task_id/"`。

分页响应包含 `count`、`next`、`previous`、`results`。每页默认 50、最多 100 条，按 `next` 继续。任务列表支持 `name`、`source`、`enabled=true|false`、`config_id` 和 `ids`，组合条件取交集。

```bash
api "$BASE/tasks/?ids=12,15,18&source=github&enabled=true&page_size=2"
```

`ids` 接收逗号分隔的十进制正整数，每项最大为 `9223372036854775807`。空值、前导零、空格、非法 ID、重复传入参数或超限均返回 400。服务端先按输入项数检查 `SENTINEL_API_BATCH_LIMIT`（默认 100），再去掉重复 ID。结果按接口的固定顺序分页，请通过响应中的 `id` 对应任务。不存在、已删除、不可见或不满足其他筛选条件的任务不会返回。读完所有分页后才能判断哪些请求 ID 未返回。此查询仅读取任务。

单条操作路由为 `POST tasks/{id}/enable/`、`pause/`、`check/`、`test-connection/`，可省略请求正文。成功时返回仅含一项的操作结果。任务不存在或已删除时返回 404，尝试检查暂停任务时返回 409。

## Agent 批量流程

保存下面示例为 `tasks.json`，将目标替换为实际仓库或包名。ID 一经分配就保存在 Agent 的配置中。示例的 `jq` 用于生成请求和提取结果。

```json
{
  "items": [
    {
      "config_id": "40b2edfa-a1a5-4bd0-9155-ac12fdb41a2d",
      "name": "仓库 Release",
      "source": "github",
      "target": {"owner": "example", "repo": "project"},
      "detections": {"release": {}},
      "notify_on_first_check": false,
      "channels": []
    },
    {
      "config_id": "cfe954a2-71e6-4b5c-a98a-de3bf2da2a5c",
      "name": "Python 包",
      "source": "pypi",
      "target": {"registry_target": "requests"},
      "detections": {"version": {}}
    }
  ]
}
```

```bash
# 预检查与提交用同一配置
jq '.dry_run = true' tasks.json | api -X POST "$BASE/tasks/bulk-upsert/" --data-binary @-
api -X POST "$BASE/tasks/bulk-upsert/" --data-binary @tasks.json > result.json
jq '.summary, (.items[] | select(.result == "failed"))' result.json

# 修正失败项后保留 UUID，重新提交。已成功且未修改的任务返回 unchanged
api -X POST "$BASE/tasks/bulk-upsert/" --data-binary @tasks.json > result.json
ids=$(jq -c '[.items[] | select(.result != "failed") | .id]' result.json)
jq -nc --argjson ids "$ids" '{ids:$ids, action:"enable"}' \
  | api -X POST "$BASE/tasks/bulk-action/" --data-binary @-
```

需要批量删除时，将 `ids` 设为明确要删除的任务 ID 数组，再单独执行。

```bash
jq -nc --argjson ids "$ids" '{ids:$ids}' \
  | api -X POST "$BASE/tasks/bulk-delete/" --data-binary @-
```

分批写入，每批默认最多 100 项，可用 `SENTINEL_API_BATCH_LIMIT` 设置。空批次、超限和同批重复 UUID 返回 400，整个请求不写任务。结构通过后每项独立提交。接口返回 `summary` 和逐项 `items`，包含从零开始的 `index`、标识、ID、结果和 `errors`。批内失败还可带 `status_code`。结果为 `created`、`updated`、`unchanged` 或 `failed`，删除用 `deleted`。预检查复用权限和校验，且新建项的 ID 为 `null`。它不会访问上游，也不会写入任务、排队或投递。

请求正文受 Django 的 `DATA_UPLOAD_MAX_MEMORY_SIZE` 限制。重复 JSON 字段或无效的 UTF-8 内容返回 400。

任务删除会停用调度、取消待发投递及重试，并从列表和有效任务统计移除任务。保留检测项、观测、事件、投递历史及 UUID。已删除任务详情返回 404，重复 DELETE 返回 204，再用原 UUID 创建或更新返回 409。删除前已发出的外部请求无法撤回。

### 批量任务操作

`POST tasks/bulk-action/` 接收 `ids` 数组和 `action` 字符串。ID 必须唯一，批量上限与其他批量写操作一致。所有动作都需要 `monitoring.operate_monitortask`。

| `action` | 行为 | 响应 |
| --- | --- | --- |
| `enable` | 立即启用任务 | 200，返回 `updated` 数量和逐项结果 `updated`、`unchanged` 或 `failed` |
| `pause` | 立即暂停任务 | 200，返回 `updated` 数量和逐项结果 `updated`、`unchanged` 或 `failed` |
| `check` | 为启用的任务排队检查 | 有受理项时返回 202 和入队凭据，暂停任务返回逐项 409 |
| `test-connection` | 排队测试连接，暂停任务也可提交 | 有受理项时返回 202 和入队凭据 |

响应包含 `action` 和 `items`。每项包含从零开始的 `index`、任务 `id`、`result` 和 `errors`。未受理项返回 `result: "failed"`、逐项 `status_code` 和原因，例如任务不存在或已删除时为 404。批量排队全部未受理时返回 409，`queued` 为 0，`batch_id` 为 `null`。

## 关联资源

通知通道、共享凭据和代理分别位于 `channels/`、`credentials/`、`proxies/`。三个集合支持 `id`（十进制正整数）和 `alias`（资源返回的唯一别名）等值过滤，组合条件取交集。请按返回值填写别名，包括大小写。无匹配时返回分页结果且 `results` 为空，参数无效返回 400。详情不存在仍返回 404。

```bash
api "$BASE/channels/?id=12&alias=release-lark"
api "$BASE/credentials/?alias=github-token"
api "$BASE/proxies/?alias=local-proxy"
```

`name` 仍可用于模糊搜索。显示名称可能重复，任务引用只接受资源别名。别名不存在或不符合字段类型时返回字段错误。通道还可按 `kind`、`enabled`、`is_default` 筛选，凭据可按 `kind` 筛选，代理可按 `scheme`、`enabled` 筛选。列表权限和分页规则照常生效，过滤在分页前进行。

各集合用 POST 创建，详情支持 GET、PATCH 和 DELETE。成功创建返回整数 `id` 和字符串 `alias`，读取响应不返回秘密字段。已经被任务、投递或旧通知配置引用的资源删除时返回 409 和原因。

### 创建并引用通知通道

创建时 `name` 为必填字符串。可设置字符串 `alias` 和布尔值 `enabled`，省略时分别由服务端生成和设为 `true`。字符串 `kind` 可为 `webhook`（默认）、`lark`、`telegram`、`dingtalk` 或 `bark`。

- `webhook` 和 `lark` 必填 HTTP(S) 字符串 `webhook_url`。Lark 可选字符串 `signing_secret`、`message_prefix`。
- `telegram` 必填字符串 `bot_token`、`chat_id`，可选正整数或 `null` 的 `message_thread_id`。
- `dingtalk` 必填字符串 `dingtalk_app_key`、`dingtalk_app_secret`、`dingtalk_robot_code`、`dingtalk_open_conversation_id`，可选字符串 `dingtalk_notes`。`dingtalk_card_template_id` 可省略，固定为 `StandardCard`。
- `bark` 必填字符串 `bark_device_key`。`bark_server_url` 是 HTTP(S) 基础地址，默认 `https://api.day.app`。`bark_group` 默认 `Release Sentinel`。`bark_level` 可取 `active`（默认）、`timeSensitive`、`passive`、`critical`。`bark_sound` 和 HTTP(S) 的 `bark_icon_url` 可留空。
- `dingtalk` 和 `bark` 可设置启用的代理别名 `proxy`，设为 `null` 时沿用 Worker 的默认通知网络。它是通道自己的网络配置。钉钉获取应用 Token 和发送卡片都使用此代理。

通道 API 与后台表单使用相同的校验。`dingtalk_app_secret` 和 `bark_device_key` 为写入字段，API 响应包含其余连接配置，实际密钥可在有权限的管理后台编辑页查看。PATCH 省略字段时保留原值。已有待投递或重试记录时，修改通道目标仍受投递快照保护。

```bash
channel=$(api -X POST "$BASE/channels/" -d '{
  "name":"示例发布通道",
  "alias":"release-lark",
  "kind":"lark",
  "webhook_url":"https://example.invalid/notify"
}')
printf '%s\n' "$channel" | jq '{id,alias}'
channel_alias=$(jq -er '.alias' <<< "$channel")
api --get "$BASE/channels/" --data-urlencode "alias=$channel_alias"
```

```bash
api -X POST "$BASE/channels/" -d '{
  "name":"示例钉钉群", "alias":"release-dingtalk", "kind":"dingtalk",
  "dingtalk_app_key":"replace-with-client-id",
  "dingtalk_app_secret":"replace-with-client-secret",
  "dingtalk_robot_code":"replace-with-robot-code",
  "dingtalk_open_conversation_id":"replace-with-open-conversation-id"
}'
api -X POST "$BASE/channels/" -d '{
  "name":"示例 Bark 设备", "alias":"release-bark", "kind":"bark",
  "bark_server_url":"https://bark.example.invalid",
  "bark_device_key":"replace-with-device-key",
  "bark_level":"timeSensitive"
}'
```

在任务的 `channels` 列表中使用各通道的 `alias`，例如 `["release-lark", "release-dingtalk", "release-bark"]`。单条新建、PATCH、批量 upsert、dry-run 和任务 JSON 导入导出都使用别名。每个绑定通道独立投递，同一类型可同时绑定多个别名。显式空列表取消所有绑定。

`POST channels/{id}/test/` 可显式排队测试通道，包括已停用的通道。保存或读取配置只操作配置。测试投递自带测试标识，无正式版本事件。根据响应的 `queue_record_id` 或 `delivery_id` 查询本次结果。钉钉的 `processQueryKey` 表示卡片请求受理，Bark 以 HTTP 成功且业务 `code` 为 `200` 表示请求受理。两种回执均需结合客户端确认实际显示。测试和通过 `POST` 或 `DELETE channels/{id}/default/` 设置或清除默认通道都需要 `monitoring.change_webhookchannel`。 [查询本次排队结果](#查询本次排队结果)

### 创建并引用共享凭据

创建时 `name` 为必填字符串，可选字符串 `description`。字符串 `kind` 可为 `token`（默认）、`ssh_key` 或 `account`，分别必填字符串 `token`、`private_key` 或 `username` 与 `password`。别名由服务端生成，后续使用响应中的值。

```bash
credential=$(api -X POST "$BASE/credentials/" -d '{
  "name":"示例 GitHub Token",
  "kind":"token",
  "token":"replace-with-test-token"
}')
printf '%s\n' "$credential" | jq '{id,alias}'
credential_alias=$(jq -er '.alias' <<< "$credential")
api --get "$BASE/credentials/" --data-urlencode "alias=$credential_alias"
```

### 创建并引用代理

创建时 `name`、`alias`、`host` 为必填字符串，`port` 为 1 至 65535 的整数。字符串 `scheme` 可为 `http`（默认）、`https` 或 `socks5`，字符串 `auth` 可为 `none`（默认）或 `password`。使用 `password` 时必填字符串 `username`、`password`。可选布尔值 `enabled`（默认 `true`）和字符串 `notes`。

```bash
proxy=$(api -X POST "$BASE/proxies/" -d '{
  "name":"示例 HTTP 代理",
  "alias":"local-proxy",
  "host":"proxy.example.invalid",
  "port":8080
}')
printf '%s\n' "$proxy" | jq '{id,alias}'
proxy_alias=$(jq -er '.alias' <<< "$proxy")
api --get "$BASE/proxies/" --data-urlencode "alias=$proxy_alias"
```

`POST proxies/{id}/test/` 需要 `system_settings.change_proxyserver`。接口同步探测，响应 `ok` 为 `true` 时包含 `status_code`、`elapsed_ms`，为 `false` 时包含 `category`、`message`。将上面三个实际返回的别名用于同一 GitHub 任务时，以下请求会设置认证和代理，并整体替换通知通道列表。

```bash
jq -nc --arg credential "$credential_alias" --arg proxy "$proxy_alias" --arg channel "$channel_alias" \
  '{target:{token_credential:$credential},proxy:$proxy,channels:[$channel]}' \
  | api -X PATCH "$BASE/tasks/$task_id/" --data-binary @-
```

## GitHub 与 GitLab Release Notes 摘要

### 创建、查询和测试 LLM 接入

`POST llm-providers/` 必填字符串 `name`、唯一 `alias`、`base_url` 和 `model`，返回 `201` 与接入配置（含 `id`）。使用 OpenAI-compatible Chat Completions 非流式接口。`base_url` 可填 `https://模型服务地址/v1`，请求时会追加 `/chat/completions`。地址须为 HTTP 或 HTTPS，不可包含认证信息、查询参数或片段。

| 可选字段 | 含义 |
| --- | --- |
| `enabled` | 布尔值，默认 `true` |
| `api_key` | 模型服务的 Key，仅写入。用 `""` 清除。无需认证的服务可省略 |
| `proxy` | 已启用代理的唯一别名，`null` 或省略表示直连。模型请求使用接入自己的代理 |
| `fallback_model` | 同一接入的备用模型 ID，最多 200 个字符，需与 `model` 不同。默认关闭，PATCH 省略保留，空字符串关闭 |
| `timeout_seconds` | 模型请求超时，整数 1–120，默认 45 秒 |
| `wait_seconds` | 事件等待摘要上限，整数 1–300，默认 75 秒 |
| `max_input_chars` | Release 正文输入上限，整数 256–200000，默认 20000 |
| `max_output_tokens` | 模型输出请求上限，整数 1–8192，默认 800 |
| `output_token_parameter` | 发送输出上限时使用的参数名，`max_tokens`（默认）或 `max_completion_tokens` |

下例复用前面的 `api` 函数。联调实际网关时，把 `model_base_url` 换成网关的 HTTPS 地址，例如 `https://models.example.org/v1`，填写网关提供的模型名称，再输入模型服务的 Key。无需认证的服务可跳过读取 Key 的命令并设 `model_key=''`。`127.0.0.1` 仅适用于模型服务和 Release Sentinel 进程处于同一网络环境的部署。

```bash
model_base_url='http://127.0.0.1:1234/v1'
model_name='your-chat-model'
read -rs model_key
provider=$(printf '%s' "$model_key" | jq -Rs --arg url "$model_base_url" --arg model "$model_name" \
  '{name:"发布说明摘要",alias:"release-summary",base_url:$url,model:$model,api_key:.}' \
  | api -X POST "$BASE/llm-providers/" --data-binary @-)
unset model_key
provider_id=$(jq -er '.id' <<< "$provider")
api "$BASE/llm-providers/?id=$provider_id&alias=release-summary&enabled=true"
# 如果目标接口要求 max_completion_tokens，可修改接入配置
api -X PATCH "$BASE/llm-providers/$provider_id/" -d '{"output_token_parameter":"max_completion_tokens"}'
api -X POST "$BASE/llm-providers/$provider_id/test/"
```

`GET llm-providers/` 使用常规分页，`id`、`alias`、`enabled` 取交集，ID 和别名为等值匹配。详情和修改使用 `GET`、`PATCH llm-providers/{id}/`。API 读取不返回模型 Key，PATCH 省略 `api_key` 或 `output_token_parameter` 时保留该字段。输出参数名非法时返回字段级 `400`。各接口检查 `system_settings` 下相应的 `view_llmprovider`、`add_llmprovider`、`change_llmprovider`、`delete_llmprovider` 权限。

`DELETE llm-providers/{id}/` 在仍有未删除任务引用接入时返回 `409`，暂停任务和关闭摘要但保留选项的任务也计入。仅有已删除任务引用时，同一事务内解除这些绑定并删除接入，保留任务及历史事件、摘要、观测和投递记录。

`POST llm-providers/{id}/test/` 需要 `system_settings.change_llmprovider`，可测试已停用的接入。它同步发出一次真实短文本请求，可能产生费用。成功为 `200` 与 `{ok:true,text,model,elapsed_ms}`。模型超时为 `504`，模型认证失败、限流或无效响应等为 `502`，返回 `ok`、`category`、`message` 和 `elapsed_ms`。Release Sentinel 自身的 Bearer Key 无效时返回 `401`。保存和查询接入不发起测试。

测试和自动摘要各自只发送所选的输出参数，数值取 `max_output_tokens`。此选项用于适配 Chat Completions 的参数差异，模型和网关的具体支持情况请通过「测试模型」确认。

### 获取可用模型

在后台填写或修改连接信息后会自动获取列表，可编辑的已有接入打开时也会查询一次。可搜索并选择返回的 ID，也可直接输入列表外的 ID。刷新、空列表或查询失败均保留当前模型，是否改选由用户决定。

- `POST llm-providers/discover-models/` 使用尚未保存的连接信息，需要 `system_settings.add_llmprovider` 权限。`base_url` 必填，`api_key` 可省略或为空，`proxy` 可选已启用代理别名或 `null`，`timeout_seconds` 可选 1 至 120 的整数，默认 45 秒。无需提供接入 ID、名称、别名或模型。
- `POST llm-providers/{id}/models/` 需要 `system_settings.change_llmprovider` 权限。空请求使用已保存配置。提供任一连接字段只覆盖本次查询，字段省略时使用已保存值。`api_key: ""` 表示本次无认证，`proxy: null` 表示本次直连。

```bash
api -X POST "$BASE/llm-providers/discover-models/" \
  -d '{"base_url":"http://127.0.0.1:1234/v1","proxy":null}'
api -X POST "$BASE/llm-providers/$provider_id/models/"
api -X POST "$BASE/llm-providers/$provider_id/models/" \
  -d '{"api_key":"","proxy":null,"timeout_seconds":10}'
```

成功返回 `200` 与 `{"ok":true,"models":[{"id":"model-a"}],"elapsed_ms":120}`。无可选项时 `models` 为空数组。无效连接参数返回 `400`，管理 API Key 无效返回 `401`，权限不足返回 `403`。上游认证失败、接口不支持或响应格式无效返回 `502`，上游超时返回 `504`。两种上游错误都返回 `ok: false`、`category`、`message` 和 `elapsed_ms`。

查询请求使用 OpenAI-compatible `GET /models`，保留 Base URL 的路径前缀。若地址以 `/chat/completions` 结尾，会查询同一前缀下的 `/models`。模型列表的响应体上限为解压后的 4 MiB。返回的可用 ID 会去重并稳定排序。列表查询只读连接和模型数据。选中的模型是否支持摘要使用的 Chat Completions，由显式「测试模型」验证。

### 备用模型

在 LLM 接入上设置 `fallback_model`。例如发送 `{"fallback_model":"vendor/alternate:free"}` 到 `PATCH llm-providers/{id}/`，将示例替换为接入方提供的实际模型 ID。模型名称不保证免费。备用模型沿用接入地址、凭据、代理和输出参数。显式测试和列表查询不会切换模型。

仅自动摘要会在模型返回空文本、无效响应、网络错误、超时、HTTP 408、429、500、502、503 或 504 时切换。收到非空 `Retry-After` 时停止本事件的模型请求。其他 HTTP 错误（如 400、401、403、404、422）也会直接回退。主模型和备用模型各最多请求一次，按事件原始截止时间调度，不延长 `wait_seconds`。成功时 `release_summary.model` 记录返回的模型名称，服务端未提供时记录实际请求的模型 ID。系统备份包含备用模型，旧备份缺少该字段时按关闭处理。

### 配置任务的摘要开关

`release_summary` 为任务配置对象，`enabled` 默认 `false`，`provider` 为接入的唯一别名或 `null`。GitHub 和 GitLab 的 Release 检测可以开启。启用摘要或更换接入引用时，会校验接入以及所选代理的启用状态。接入事后停用时，已有任务仍可保存与摘要无关的变更。

新增任务可传入此对象。PATCH 和批量更新省略对象时保留原值，提供对象时按字段合并。只传 `enabled:false` 可保留接入，传 `provider:null` 清空引用时须保证最终开关为关闭。已开启摘要的任务改用不支持摘要的来源或移除 Release 检测时，须在同一请求中传入 `enabled:false`。单独修改摘要配置保留检测基线、调度和历史投递。

```bash
api -X PATCH "$BASE/tasks/$task_id/" -d '{"release_summary":{"enabled":true,"provider":"release-summary"}}'
api "$BASE/tasks/?release_summary_enabled=true&release_summary_provider=release-summary"
# 替换为已经创建的另一个接入别名
api -X PATCH "$BASE/tasks/$task_id/" -d '{"release_summary":{"provider":"another-model"}}'
# 关闭时保留接入选择。若还要清空，可同时传 provider:null
api -X PATCH "$BASE/tasks/$task_id/" -d '{"release_summary":{"enabled":false}}'
```

两个任务筛选条件可与 `source`、`ids` 等一起使用。`release_summary_enabled` 只接受 `true` 或 `false`，`release_summary_provider` 按别名精确匹配。批量预检查和实际 upsert 使用同一套字段和校验。以下为已有 GitHub 或 GitLab Release 任务批量启用，沿用原任务的 `config_id`。创建新任务时仍须提供来源、目标和检测规则。

```bash
task_config_id=$(api "$BASE/tasks/$task_id/" | jq -er '.config_id')
batch=$(jq -nc --arg id "$task_config_id" \
  '{items:[{config_id:$id,release_summary:{enabled:true,provider:"release-summary"}}]}')
jq '.dry_run = true' <<< "$batch" | api -X POST "$BASE/tasks/bulk-upsert/" --data-binary @-
printf '%s' "$batch" | api -X POST "$BASE/tasks/bulk-upsert/" --data-binary @-
```

任务 JSON 导入导出同样使用 `release_summary`。跨部署导入前请建立同别名接入，并启用需要实际使用的接入。任务导出只携带开关和引用，模型地址与 Key 由接入单独管理。

### 查看事件摘要和投递结果

`GET events/{uuid}/` 和事件列表返回只读的 `release_summary`。字段为 `status`、`text`、`provider`（记录的别名）、`provider_id`、`model`（实际使用的模型）、`generated_at`、`error`、`input_truncated`。结果中没有 Release 正文输入快照或模型 Key。

```bash
event_id=$(api "$BASE/events/?task_id=$task_id&kind=release" | jq -er '.results[0].id')
api "$BASE/events/$event_id/" | jq '.release_summary'
```

| 状态 | 含义 |
| --- | --- |
| `not_generated` | 事件没有摘要记录，例如升级前的事件或未启用摘要 |
| `pending`、`running` | 等待摘要或正在处理 |
| `succeeded` | 已生成并保存摘要 |
| `skipped` | 无正文或创建事件时接入不可用等 |
| `failed` | 调用失败、超出等待期限或执行在重启时中断。原因见 `error` |
| `canceled` | 任务或接入配置在处理期间失效，例如关闭摘要或停用接入 |

正式检查产生符合条件的 Release 或首次观测事件时会安排自动摘要，GitHub 的预发布事件也支持。首轮只为选中的 Release 安排一次摘要，各通道共用。HTTP 304 的有效缓存也可产生事件。缓存只有摘录时，摘要按事件保存的 GitHub Release ID 或 GitLab tag 补取正文。静默建基线、无新事件的检查、连接测试、配置保存、预检查、浏览历史、投递重试与人工补发均不调用模型。`input_truncated` 表示摘要采用截断输入。GitHub 通知的 256 字符原文摘录由 `detections.release.notify_release_notes` 控制，GitLab 发布说明存在时会显示摘录。

各通道等待该事件的摘要结果或回退决定。成功时 Telegram、飞书／Lark 和钉钉添加「AI 摘要」，Bark 在移动通知正文优先使用摘要，通用 Webhook 增加独立的 `release_summary`。原 Release 链接照常保留。摘要为空、失败、超时或停用时按原通知配置继续投递，检测结果照常保存。

飞书／Lark 会在摘要失败、跳过或取消时附加简短状态提示，其他通道保留原内容。

Worker 同时只调用一个模型。每条事件最多调用一次主模型和一次已配置的备用模型。等待期限从发现事件开始计算，包含排队时间。模型在期限内完成且事件尚未回退或取消时，即使短暂的数据库写入延迟跨过期限，也会采用摘要。实际超过期限时按原内容回退。回退、取消或删除之后返回的结果不改变已确定的内容。重启后，仍在期限内的 `pending` 记录可以继续，`running` 记录以执行中断结束。重试和补发复用既有内容，已生成的摘要随事件保留。

## 查询本次排队结果

立即检查、连接测试、测试通知和补发成功入队时返回 202。任务操作的响应包含实际受理数 `queued`、`batch_id` 和逐项 `items`，其中 `result: "queued"` 的条目包含任务 `id`、`queue_record_id`、`revision` 和 `queued_at`。测试通知与投递补发在响应顶层返回 `batch_id`、`delivery_id`、`channel_id`、`queue_record_id`、`revision` 和 `queued_at`。

用本次响应中的 `batch_id` 查询 `GET queue-records/?batch_id=…`。任务 `config_id` 用于匹配任务配置，入队时另行生成批次 UUID。也可通过 `GET queue-records/{id}/` 查看单条，或组合使用 `task_id`、`delivery_id`、`channel_id`、`kind`、`status` 过滤。记录包含 `id`、`batch_id`、`object_name`、`kind`、`status`、`task_id`、`delivery_id`、`channel_id`、请求修订号 `revision`、`queued_at`、`started_at`、`finished_at` 和文本字段 `result`、`error`。任务操作的通道和投递 ID 可为空，测试通知可无任务，旧记录的请求修订号或已清理对象的 ID 也可为空。通过本次记录的 `status`、`result` 和 `error` 判断本次执行。

| 字段 | 枚举 |
| --- | --- |
| `kind` | `check`（立即检查）、`connection_test`（连接测试）、`test_notification`（测试通知）、`retry_delivery`（补发） |
| 非终态 | `pending`（已排队）、`running`（执行中）、`retry`（等待重试） |
| 终态 | `succeeded`（成功）、`failed`（失败）、`canceled`（取消，例如被新请求替代） |

GitHub 限流延期时，检查或连接测试保持 `pending`。`available_at` 为最早可恢复执行的时间，`result` 说明等待原因，`error` 留空。其他未延期记录的 `available_at` 为 `null`。到达该时间后仍由 Worker 按队列执行。用原队列记录继续查询即可。

每次轮询读完该批次的所有分页，并用受理响应中的 `queue_record_id` 对照结果。收齐且全部进入终态后，分别报告成功、失败、取消。空结果、缺少受理记录或任何记录仍在执行时继续等待。任务操作记录需要任务查看权限，补发记录需要投递查看权限，测试通知记录需要通道或投递查看权限。等待超时表示本次执行尚未确认完成。

### Agent 批量检查示例

沿用上面的 `BASE` 和 `RS_API_KEY`，把命令中的数字换成已启用任务的实际 ID。示例只用 Python 标准库，最多等待 90 秒，轮询间隔 2 秒。

```bash
export BASE RS_API_KEY
python3 - 12 15 18 <<'PY'
import http.client
import json
import os
import sys
from contextlib import closing
from time import monotonic, sleep
from urllib.parse import urlencode, urljoin, urlsplit

base = os.environ["BASE"].rstrip("/")
origin = urlsplit(base)
headers = {
    "Authorization": f'Bearer {os.environ["RS_API_KEY"]}',
    "Content-Type": "application/json",
}

def request(url, expected_status, payload=None, timeout=5):
    target = urlsplit(url)
    if (target.scheme, target.netloc) != (origin.scheme, origin.netloc):
        raise SystemExit("分页链接不属于当前 API 地址")
    mode = http.client.HTTPSConnection if target.scheme == "https" else http.client.HTTPConnection
    path = target.path + (f"?{target.query}" if target.query else "")
    with closing(mode(target.netloc, timeout=timeout)) as connection:
        if payload is None:
            connection.request("GET", path, headers=headers)
        else:
            connection.request("POST", path, json.dumps(payload), headers)
        response = connection.getresponse()
        body = response.read()
        if response.status != expected_status:
            raise SystemExit(f"HTTP {response.status} {body.decode(errors='replace')}")
        return json.loads(body)

task_ids = [int(value) for value in sys.argv[1:]]
receipt = request(f"{base}/tasks/bulk-action/", 202, {"ids": task_ids, "action": "check"})
expected = {item["queue_record_id"] for item in receipt["items"] if item["result"] == "queued"}
rejected = [item for item in receipt["items"] if item["result"] != "queued"]
if rejected:
    print("未受理", json.dumps(rejected, ensure_ascii=False))
if not expected or len(expected) != receipt["queued"]:
    raise SystemExit("受理响应缺少队列记录 ID")

terminal = {"succeeded": "成功", "failed": "失败", "canceled": "取消"}
query = urlencode({"batch_id": receipt["batch_id"]})
deadline = monotonic() + 90
while monotonic() < deadline:
    url = f"{base}/queue-records/?{query}"
    records = {}
    while url:
        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        try:
            page = request(url, 200, timeout=min(5, remaining))
        except TimeoutError:
            break
        records.update((row["id"], row) for row in page["results"] if row["id"] in expected)
        url = urljoin(url, page["next"]) if page["next"] else None
    if url is None and records.keys() == expected and all(
        row["status"] in terminal for row in records.values()
    ):
        for status, label in terminal.items():
            group = [row for row in records.values() if row["status"] == status]
            print(label, json.dumps(group, ensure_ascii=False))
        sys.exit(1 if rejected or any(row["status"] != "succeeded" for row in records.values()) else 0)
    sleep(min(2, max(0, deadline - monotonic())))

print("等待超时，尚未确认执行完成", receipt["batch_id"], file=sys.stderr)
sys.exit(2)
PY
```

## 历史和运行数据

以下均为 GET 路径。集合接受分页参数和表中的筛选参数，详情直接返回对应记录。

| 集合 | 详情 | 过滤 | 主要响应字段 |
| --- | --- | --- | --- |
| `detections/` | `detections/{id}/` | `task_id`、`kind`、`enabled` | 检测项 ID、任务 ID、规则、基线代次与检测状态 |
| `observations/` | `observations/{id}/` | `task_id`、`detection_id`、`generation` | 观测 ID、任务和检测项 ID、基线代次、`key`、`value` 和观测时间 |
| `events/` | `events/{uuid}/` | `task_id`、`detection_id`、`event_type`、`source`、`kind` | `id`（UUID）、`task_id`、`config_id`、`task_name`、`repository`、`detection_id`、`source`、`kind`、`event_type`、`incident_id`、`old_value`、`new_value`、`details`、`url`、`discovered_at`、`upstream_at` |
| `deliveries/` | `deliveries/{id}/` | `task_id`、`event_id`（UUID）、`channel_id`、`status` | `id`、`task_id`、`task_name`、`config_id`、`event_id`、`channel_id`、`status`、`attempts`、`cycle_attempts`、`manual_retries`、`last_manual_retry_at`、`next_attempt_at`、`last_error`、`response_status`、`upstream_request_id`、`upstream_code`、`created_at`、`updated_at` |

事件可按首次观测（`initial_observation`）、发布（`release_published`）、故障（`source_failed`）、恢复（`source_recovered`）等类型筛选，完整枚举见 OpenAPI。首次观测事件包含观测时的当前值，旧值为空，发现时间和上游时间独立记录。事件由 Worker 产生。投递状态包括 `pending`、`retry`、`sent`、`failed`、`canceled`。钉钉和 Bark 的 `sent` 表示上游受理，回执可查看 `upstream_request_id`、`upstream_code`。通知通道测试的投递可无事件和任务，按 `channel_id` 或本次测试的队列记录定位。

```bash
api "$BASE/events/?task_id=17&event_type=release_published"
api "$BASE/events/?task_id=17&event_type=initial_observation"
api "$BASE/deliveries/?task_id=17&channel_id=12&status=failed"
api "$BASE/deliveries/56/"
api "$BASE/overview/"
api -X POST "$BASE/detections/32/rebaseline/"
api -X POST "$BASE/deliveries/56/retry/"
```

示例数字 ID 请换成实际响应值。补发需要 `monitoring.view_delivery`，同时具有 `monitoring.retry_delivery` 或 `monitoring.change_delivery`。接口返回 JSON 错误，常见状态为 400 参数无效、401 Key 无效、403 权限不足、404 记录不存在、409 标识、引用或当前状态冲突。

## 升级

升级前停止旧 Web 和 Worker，备份原 SQLite 文件，更新安装并保留原数据库路径和凭据密钥。执行 `release-sentinel migrate --noinput` 后启动服务。首次部署管理 API 时由超级管理员创建 Key。输出参数迁移为已有 LLM 接入填入 `max_tokens`。`monitoring.0015_initial_observation` 将现有任务的首次通知开关关闭，并结束全部现有检测项的首次资格，包括仍未成功检查的旧检测项。原基线、事件、绑定、缓存与投递记录继续保留。

`monitoring.0017_dingtalk_bark_channels` 增加两种通道的配置和投递回执字段。已有通道及投递沿用原标识与目标，已有投递的两个新回执字段初始为空字符串。
