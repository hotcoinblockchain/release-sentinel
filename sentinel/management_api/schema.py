from django.http import JsonResponse
from django.views.decorators.http import require_safe

from sentinel.monitoring.models import (
    DINGTALK_STANDARD_CARD, CredentialReference, Delivery, Detection, MonitorTask, QueueRecord, ReleaseSummary,
    UpdateEvent, WebhookChannel,
)
from sentinel.monitoring.pattern_filters import MAX_GLOB_PATTERN_LENGTH, MAX_GLOB_PATTERNS, PATTERN_RULE
from sentinel.monitoring.release_emphasis import GROUP_LABELS, MAX_KEYWORD_LENGTH, MAX_KEYWORDS_PER_GROUP
from sentinel.monitoring.source_config import GITHUB_RELEASE_DEFAULT_SCAN_PAGES, GITHUB_RELEASE_MAX_SCAN_PAGES
from sentinel.monitoring.task_config_io import DETECTION_RULES, TARGET_FIELDS
from sentinel.system_settings.models import LLMProvider, ProxyServer

from .common import batch_limit


TEXT = {"type": "string"}
INTEGER = {"type": "integer"}
ID = {"type": "integer", "format": "int64", "minimum": 1, "maximum": 2**63 - 1}
UUID = {"type": "string", "format": "uuid"}
BOOLEAN = {"type": "boolean"}
TIME = {"type": "string", "format": "date-time"}
SECRET = {**TEXT, "writeOnly": True}
DETAIL = {"type": "object"}
PATTERNS = {
    "oneOf": [
        {**TEXT, "maxLength": MAX_GLOB_PATTERN_LENGTH},
        {"type": "array", "maxItems": MAX_GLOB_PATTERNS,
         "items": {**TEXT, "minLength": 1, "maxLength": MAX_GLOB_PATTERN_LENGTH}},
    ],
    "description": "单个 glob 字符串或 glob 字符串数组；多个模式按 OR 匹配，区分大小写，排除优先。",
}


def obj(properties, required=()):
    schema = {"type": "object", "properties": properties, "additionalProperties": False}
    if required:
        schema["required"] = list(required)
    return schema


def array(items):
    return {"type": "array", "items": items}


def nullable(schema):
    return {**schema, "nullable": True}


def choice(values):
    return {**TEXT, "enum": list(values)}


def ref(name):
    return {"$ref": f"#/components/schemas/{name}"}


def page(items):
    link = {**TEXT, "nullable": True}
    return obj({"count": INTEGER, "next": link, "previous": link, "results": array(items)})


def config_schemas(*, create=False):
    targets = {
        key: TEXT
        for keys in TARGET_FIELDS.values() for key in keys if not key.endswith("_env")
    }
    targets["registry_token"] = SECRET
    rules = {}
    rule_types = {bool: BOOLEAN, int: INTEGER, str: TEXT, dict: DETAIL, PATTERN_RULE: PATTERNS}
    for kinds in DETECTION_RULES.values():
        for kind, fields in kinds.items():
            rules.setdefault(str(kind), {}).update({name: rule_types[value[1]] for name, value in fields.items()})
    rules["release"].update(
        scan_pages={
            **INTEGER, "minimum": 1, "maximum": GITHUB_RELEASE_MAX_SCAN_PAGES,
            "description": "仅适用于 GitHub Release。每次检查最多扫描的页数。"
            f"新建默认 {GITHUB_RELEASE_DEFAULT_SCAN_PAGES} 页，修改现有 Release 检测时省略则保留原值。",
        },
        emphasis_enabled={**BOOLEAN, "description": "适用于 GitHub 和 GitLab Release。新建默认关闭，更新时省略则保留原值。"},
        emphasis_keywords={
            **obj({
                group: {**array({**TEXT, "minLength": 1, "maxLength": MAX_KEYWORD_LENGTH}),
                        "maxItems": MAX_KEYWORDS_PER_GROUP, "description": label}
                for group, label in GROUP_LABELS.items()
            }),
            "description": "适用于 GitHub 和 GitLab Release。提供时整体替换自定义词库。省略字段保留原有覆盖，"
            "省略分组或提交空对象使用默认关键词，分组空数组停用该组。",
        },
    )
    if create:
        rules["release"]["scan_pages"]["default"] = GITHUB_RELEASE_DEFAULT_SCAN_PAGES
    detection_properties = {kind: obj(fields) for kind, fields in rules.items()}
    detection_properties["release"]["description"] = "GitHub、GitLab 的 include 和 exclude 按标签名称匹配 glob，排除优先。"
    return {
        "config_id": UUID, "name": TEXT, "software_group": TEXT,
        "source": {**TEXT, "enum": list(MonitorTask.Source.values)},
        "interval_minutes": {**INTEGER, "minimum": 1}, "enabled": BOOLEAN,
        "failure_alerts_enabled": BOOLEAN, "failure_threshold": {**INTEGER, "minimum": 1},
        "notify_on_first_check": {
            **BOOLEAN, "description": "适用于所有数据源。首次完整成功的检查最多为每个检测项生成一条首次观测事件，"
            "其余符合筛选条件的对象纳入基线。新建时省略默认开启，更新时省略保留原值。",
        },
        "target": {**obj(targets), "description": "按来源校验。相同来源按字段合并，切换来源时提交新目标。"},
        "detections": {**obj(detection_properties),
                       "description": "提供时整体替换检测规则。"},
        "channels": {**array(TEXT), "description": "通知通道别名，提供时整体替换。"},
        "proxy": {**TEXT, "nullable": True, "description": "已启用代理的别名或 null。"},
        "release_summary": {
            **obj({"enabled": BOOLEAN, "provider": nullable(TEXT)}),
            "description": "GitHub 和 GitLab Release 摘要配置。PATCH/upsert 按字段合并。开启时引用可用的 LLM 别名，null 清空引用。",
        },
    }


def resource_schemas():
    def alias_field(model):
        return {**TEXT, "pattern": r"^[-_a-zA-Z0-9]+$", "maxLength": model._meta.get_field("alias").max_length}

    def channel_text(name, **options):
        return {**TEXT, "maxLength": WebhookChannel._meta.get_field(name).max_length, **options}

    fields = {
        "Channel": {
            "name": TEXT, "alias": alias_field(WebhookChannel), "kind": choice(WebhookChannel.Kind.values),
            "enabled": BOOLEAN, "webhook_url": SECRET, "signing_secret": SECRET, "message_prefix": TEXT,
            "bot_token": SECRET, "chat_id": TEXT, "message_thread_id": nullable({**INTEGER, "minimum": 1}),
            "dingtalk_app_key": channel_text("dingtalk_app_key", minLength=1),
            "dingtalk_app_secret": {**SECRET, "minLength": 1, "maxLength": 1024},
            "dingtalk_robot_code": channel_text("dingtalk_robot_code", minLength=1),
            "dingtalk_open_conversation_id": channel_text("dingtalk_open_conversation_id", minLength=1),
            "dingtalk_card_template_id": {
                **choice((DINGTALK_STANDARD_CARD,)), "description": "钉钉普通版群聊互动卡片使用的固定模板。",
            },
            "dingtalk_notes": TEXT,
            "bark_server_url": channel_text(
                "bark_server_url", format="uri", description="Bark 服务器基础地址。发送时追加 /push。",
            ),
            "bark_device_key": {**SECRET, "minLength": 1, "maxLength": 512},
            "bark_group": channel_text("bark_group"),
            "bark_level": {
                **choice(WebhookChannel.BarkLevel.values), "description": "critical 的提醒行为取决于设备权限和设置。",
            },
            "bark_sound": channel_text("bark_sound"),
            "bark_icon_url": channel_text("bark_icon_url", description="HTTP 或 HTTPS 图标地址，空字符串清空。"),
            "proxy": {**nullable(alias_field(ProxyServer)),
                      "description": "钉钉和 Bark 可指定代理别名，null 表示沿用 Worker 默认通知网络。"},
        },
        "Credential": {
            "name": TEXT, "kind": {**TEXT, "enum": ["token", "ssh_key", "account"]},
            "description": TEXT, "token": SECRET, "private_key": SECRET, "username": SECRET,
            "password": SECRET,
        },
        "Proxy": {
            "name": TEXT, "alias": alias_field(ProxyServer), "scheme": choice(ProxyServer.Scheme.values),
            "host": TEXT, "port": {**INTEGER, "minimum": 1, "maximum": 65535},
            "auth": choice(ProxyServer.Auth.values),
            "username": SECRET, "password": SECRET, "enabled": BOOLEAN, "notes": TEXT,
        },
    }

    def create(name, choices, *, type_field="kind", required=("name",)):
        schema = obj(fields[name], required)
        schema["properties"] = {**fields[name], type_field: {**fields[name][type_field], "default": choices[0][0]}}
        schema["oneOf"] = [
            {"properties": {type_field: choice((value,))}, **({"required": list(keys)} if keys else {})}
            for value, keys in choices
        ]
        return schema

    channel_create = create("Channel", (
        ("webhook", ("webhook_url",)),
        ("lark", ("kind", "webhook_url")),
        ("telegram", ("kind", "bot_token", "chat_id")),
        ("dingtalk", ("kind", "dingtalk_app_key", "dingtalk_app_secret", "dingtalk_robot_code", "dingtalk_open_conversation_id")),
        ("bark", ("kind", "bark_device_key")),
    ))
    for field in ("dingtalk_card_template_id", "bark_server_url", "bark_group", "bark_level"):
        channel_create["properties"][field] = {
            **fields["Channel"][field], "default": WebhookChannel._meta.get_field(field).get_default(),
        }

    responses = {
        "Channel": {"is_default": BOOLEAN, "created_at": TIME, "updated_at": TIME},
        "Credential": {"alias": TEXT, "kind": choice(CredentialReference.Kind.values)},
        "Proxy": {},
    }
    return {
        **{name: obj(properties) for name, properties in fields.items()},
        **{
            name + "Read": obj({
                "id": ID, **{key: value for key, value in properties.items() if not value.get("writeOnly")},
                **responses[name],
            })
            for name, properties in fields.items()
        },
        "ChannelCreate": channel_create,
        "CredentialCreate": create("Credential", (
            ("token", ("token",)),
            ("ssh_key", ("kind", "private_key")),
            ("account", ("kind", "username", "password")),
        )),
        "ProxyCreate": create("Proxy", (
            ("none", ()),
            ("password", ("auth", "username", "password")),
        ), type_field="auth", required=("name", "alias", "host", "port")),
    }


def history_schemas():
    return {
        "ReleaseSummary": obj({
            "status": choice(("not_generated", *ReleaseSummary.Status.values)), "text": TEXT,
            "provider": nullable(TEXT), "provider_id": nullable(ID), "model": TEXT,
            "generated_at": nullable(TIME), "error": TEXT, "input_truncated": BOOLEAN,
        }),
        "QueueRecord": obj({
            "id": ID, "batch_id": UUID, "kind": choice(QueueRecord.Kind.values), "object_name": TEXT,
            "status": {**choice(QueueRecord.Status.values),
                       "description": "pending、running、retry 尚未结束。GitHub 限流延期时仍为 pending。"
                                      "succeeded、failed、canceled 为终态。"},
            "task_id": nullable(ID), "channel_id": nullable(ID), "delivery_id": nullable(ID),
            "revision": nullable(INTEGER), "queued_at": TIME,
            "available_at": {**nullable(TIME), "description": "限流延期的最早可执行时间，其他情况为 null。"},
            "started_at": nullable(TIME),
            "finished_at": nullable(TIME), "result": TEXT, "error": TEXT,
        }),
        "Event": obj({
            "id": UUID, "task_id": ID, "config_id": UUID, "task_name": TEXT, "repository": TEXT,
            "detection_id": ID, "source": choice(MonitorTask.Source.values),
            "kind": choice(Detection.Kind.values), "event_type": choice(UpdateEvent.Type.values),
            "incident_id": nullable(UUID), "old_value": TEXT, "new_value": TEXT,
            "details": DETAIL, "url": TEXT, "discovered_at": TIME, "upstream_at": nullable(TIME),
            "release_summary": ref("ReleaseSummary"),
        }),
        "Delivery": obj({
            "id": ID, "task_id": nullable(ID), "task_name": nullable(TEXT), "config_id": nullable(UUID),
            "event_id": nullable(UUID), "channel_id": ID, "status": choice(Delivery.Status.values),
            "attempts": INTEGER, "cycle_attempts": INTEGER, "manual_retries": INTEGER,
            "last_manual_retry_at": nullable(TIME), "next_attempt_at": nullable(TIME),
            "last_error": TEXT, "response_status": nullable(INTEGER), "upstream_request_id": TEXT, "upstream_code": TEXT,
            "created_at": TIME, "updated_at": TIME,
        }),
    }


def build_schema():
    config = config_schemas()
    resources = resource_schemas()
    receipt = {"queue_record_id": ID, "revision": nullable(INTEGER), "queued_at": TIME}
    task_action_item = obj({
        "index": INTEGER, "id": ID, "result": choice(("updated", "unchanged", "queued", "failed")),
        "errors": DETAIL, "status_code": INTEGER, **receipt,
    }, ("index", "id", "result", "errors"))
    schemas = {
        "TaskCreate": obj({**config_schemas(create=True),
                           "notify_on_first_check": {**config["notify_on_first_check"], "default": True}},
                          ("name", "source", "target", "detections")),
        "TaskPatch": obj({**config, "config_id": {**UUID, "description": "可提交原 UUID，不可修改。"}}),
        "Task": obj({**config, "id": ID, "runtime": DETAIL,
                     "result": {**TEXT, "enum": ["updated", "unchanged"], "readOnly": True}}),
        "BulkUpsert": obj({
            "items": {**array(obj(config, ("config_id",))), "minItems": 1, "maxItems": batch_limit()},
            "dry_run": {**BOOLEAN, "default": False},
        }, ("items",)),
        "BulkResult": obj({"dry_run": BOOLEAN, "summary": DETAIL, "items": array(obj({
            "index": INTEGER, "config_id": UUID, "id": {**ID, "nullable": True},
            "result": {**TEXT, "enum": ["created", "updated", "unchanged", "deleted", "failed"]},
            "errors": DETAIL, "status_code": INTEGER,
        }))}),
        "TaskStateActionResult": obj({
            "action": choice(("enable", "pause")), "updated": INTEGER, "items": array(task_action_item),
        }),
        "Queued": obj({
            "action": choice(("check", "test-connection")), "message": TEXT, "batch_id": UUID,
            "queued": {**INTEGER, "minimum": 1}, "items": array(task_action_item),
        }, ("action", "message", "batch_id", "queued", "items")),
        "TaskQueueRejected": obj({
            "action": choice(("check", "test-connection")), "message": TEXT,
            "batch_id": nullable(UUID), "queued": {**INTEGER, "enum": [0]}, "items": array(task_action_item),
        }),
        "DeliveryQueued": obj({
            "message": TEXT, "batch_id": UUID, "delivery_id": ID, "channel_id": ID, **receipt,
        }, ("message", "batch_id", "delivery_id", "channel_id", *receipt)),
        **history_schemas(),
        **resources,
    }
    provider_fields = {
        "name": {**TEXT, "maxLength": 150}, "alias": {**TEXT, "pattern": r"^[-_a-zA-Z0-9]+$", "maxLength": 100},
        "enabled": {**BOOLEAN, "default": True}, "base_url": {**TEXT, "format": "uri", "maxLength": 500},
        "model": {**TEXT, "maxLength": 200},
        "fallback_model": {
            **TEXT, "maxLength": 200, "default": "",
            "description": "同一接入的备用模型 ID。仅自动摘要可切换一次，空字符串关闭，PATCH 省略时保留。",
        },
        "proxy": {**nullable(TEXT), "description": "代理的唯一别名，null 表示直连。"},
        "timeout_seconds": {
            **INTEGER, "minimum": 1, "maximum": 120,
            "default": LLMProvider._meta.get_field("timeout_seconds").get_default(),
        },
        "wait_seconds": {
            **INTEGER, "minimum": 1, "maximum": 300,
            "default": LLMProvider._meta.get_field("wait_seconds").get_default(),
        },
        "max_input_chars": {**INTEGER, "minimum": 256, "maximum": 200000, "default": 20000},
        "max_output_tokens": {**INTEGER, "minimum": 1, "maximum": 8192, "default": 800},
        "output_token_parameter": {
            **choice(LLMProvider.OutputTokenParameter.values),
            "default": LLMProvider.OutputTokenParameter.MAX_TOKENS,
            "description": "Chat Completions 只发送所选参数，数值取 max_output_tokens。PATCH 省略时保留原值。",
        },
    }
    provider_write = {**provider_fields, "api_key": {
        **SECRET, "maxLength": 4096, "description": "可省略或留空，PATCH 显式空字符串清除。",
    }}
    discovery_fields = {
        "base_url": provider_write["base_url"],
        "api_key": {**SECRET, "maxLength": 4096, "description": "空字符串表示本次不使用认证。"},
        "proxy": provider_write["proxy"],
        "timeout_seconds": {**INTEGER, "minimum": 1, "maximum": 120},
    }
    schemas.update({
        "LLMProvider": obj({"id": ID, **provider_fields}),
        "LLMProviderCreate": obj(provider_write, ("name", "alias", "base_url", "model")),
        "LLMProviderPatch": obj(provider_write),
        "LLMTestResult": obj({"ok": BOOLEAN, "text": TEXT, "model": TEXT, "elapsed_ms": INTEGER}),
        "LLMTestError": obj({"ok": BOOLEAN, "category": TEXT, "message": TEXT, "elapsed_ms": INTEGER}),
        "LLMDiscoverModels": obj({**discovery_fields, "timeout_seconds": provider_write["timeout_seconds"]}, ("base_url",)),
        "LLMDiscoverOverrides": obj(discovery_fields),
        "LLMModelList": obj({
            "ok": {**BOOLEAN, "enum": [True]},
            "models": array(obj({"id": {**TEXT, "minLength": 1, "maxLength": 200}}, ("id",))),
            "elapsed_ms": {**INTEGER, "minimum": 0},
        }, ("ok", "models", "elapsed_ms")),
    })
    ids = {**array(ID), "minItems": 1, "maxItems": batch_limit()}
    write_ids = {**ids, "uniqueItems": True}
    paths = {}

    def operation(path, method, summary, *, code=200, request=None, response=DETAIL, filters=(), paginated=False,
                  query_parameters=()):
        parameters = []
        if "{id}" in path:
            parameters.append({"name": "id", "in": "path", "required": True,
                               "schema": UUID if path.startswith("/events/") else ID})
        parameters.extend({"name": name, "in": "query", "schema": schema} for name, schema in filters)
        parameters.extend(query_parameters)
        if paginated:
            parameters += [
                {"name": "page", "in": "query", "schema": INTEGER},
                {"name": "page_size", "in": "query", "schema": {**INTEGER, "maximum": 100}},
            ]
            response = page(response)
        accepted = {"description": "已排队" if code == 202 else "成功"}
        if code != 204:
            accepted["content"] = {"application/json": {"schema": response}}
        operation_id = method + "_" + path.strip("/").replace("/", "_").replace("-", "_").replace("{id}", "id")
        node = {"summary": summary, "operationId": operation_id, "responses": {
            str(code): accepted, "400": {"description": "参数错误"}, "401": {"description": "Key 无效"},
            "403": {"description": "权限不足"}, "404": {"description": "记录不存在"},
            "409": {"description": "配置或引用冲突"},
        }}
        if parameters:
            node["parameters"] = parameters
        if request is not None:
            node["requestBody"] = {"required": True, "content": {"application/json": {"schema": request}}}
        paths.setdefault(path, {})[method] = node

    operation("/tasks/", "get", "列出监控任务", response=ref("Task"), paginated=True,
              filters=(("name", TEXT), ("source", choice(MonitorTask.Source.values)), ("enabled", BOOLEAN),
                       ("config_id", UUID), ("release_summary_enabled", BOOLEAN),
                       ("release_summary_provider", {**TEXT, "description": "精确匹配 LLM 接入别名。"})),
              query_parameters=({
                  "name": "ids", "in": "query", "style": "form", "explode": False, "schema": ids,
                  "description": "逗号分隔的十进制正整数，禁止前导零。先校验数量再去重，与其他条件取交集。"
                                 "按列表顺序分页，读完全部分页后再核对缺失 ID。",
                  "example": [12, 15, 18],
              },))
    operation("/tasks/", "post", "创建暂停任务，可明确启用", code=201,
              request=ref("TaskCreate"), response=ref("Task"))
    operation("/tasks/{id}/", "get", "读取任务配置和运行状态", response=ref("Task"))
    operation("/tasks/{id}/", "patch", "更新已提供的配置字段", request=ref("TaskPatch"), response=ref("Task"))
    operation("/tasks/{id}/", "delete", "逻辑删除任务并保留历史", code=204)
    operation("/tasks/bulk-upsert/", "post", "按 config_id 批量新增或更新，支持预检查",
              request=ref("BulkUpsert"), response=ref("BulkResult"))
    operation("/tasks/bulk-delete/", "post", "按 ID 批量删除",
              request=obj({"ids": write_ids}, ("ids",)), response=ref("BulkResult"))
    actions = {"enable": "启用任务", "pause": "暂停任务", "check": "排队检查", "test-connection": "排队连接测试"}
    operation("/tasks/bulk-action/", "post", "按 ID 批量操作，检查和连接测试返回 202",
              request=obj({"ids": write_ids, "action": choice(actions)}, ("ids", "action")),
              response=ref("TaskStateActionResult"))
    paths["/tasks/bulk-action/"]["post"]["description"] = (
        "四种操作均需 monitoring.operate_monitortask。enable、pause 同步返回 200。"
        "check、test-connection 有受理项即返回 202，每个已受理项包含队列记录 ID、修订号及入队时间。"
        "未受理项包含 status_code 和 errors，全部未受理时返回 409。"
    )
    paths["/tasks/bulk-action/"]["post"]["responses"]["202"] = {
        "description": "已排队", "content": {"application/json": {"schema": ref("Queued")}},
    }
    no_queue = {"description": "没有受理项，batch_id 为 null",
                "content": {"application/json": {"schema": ref("TaskQueueRejected")}}}
    paths["/tasks/bulk-action/"]["post"]["responses"]["409"] = no_queue
    for action, summary in actions.items():
        queued = action in ("check", "test-connection")
        operation(f"/tasks/{{id}}/{action}/", "post", summary, code=202 if queued else 200,
                  response=ref("Queued") if queued else ref("TaskStateActionResult"))
        if queued:
            paths[f"/tasks/{{id}}/{action}/"]["post"]["responses"]["409"] = no_queue

    for resource, component, label in (("channels", "Channel", "通知通道"),
                                        ("credentials", "Credential", "共享凭据"),
                                        ("proxies", "Proxy", "代理")):
        filters = {
            "channels": (("kind", choice(WebhookChannel.Kind.values)), ("enabled", BOOLEAN), ("is_default", BOOLEAN)),
            "credentials": (("kind", choice(CredentialReference.Kind.values)),),
            "proxies": (("scheme", choice(ProxyServer.Scheme.values)), ("enabled", BOOLEAN)),
        }[resource]
        alias = {**TEXT, "pattern": r"^[-_a-zA-Z0-9]+$", "maxLength": 100 if resource == "proxies" else 80,
                 "description": "等值匹配已有别名，区分大小写，与其他筛选条件取交集。"}
        response = ref(component + "Read")
        operation(f"/{resource}/", "get", f"查询{label}", paginated=True, response=response,
                  filters=(("name", {**TEXT, "description": "按显示名称模糊搜索。"}),
                           ("id", {**ID, "description": "精确匹配资源 ID。"}),
                           ("alias", alias), *filters))
        paths[f"/{resource}/"]["get"]["responses"]["400"]["description"] = "过滤参数无效，包括空白或重复的 id、alias。"
        operation(f"/{resource}/", "post", f"新增{label}", code=201,
                  request=ref(component + "Create"), response=response)
        operation(f"/{resource}/{{id}}/", "get", f"查看{label}", response=response)
        operation(f"/{resource}/{{id}}/", "patch", f"修改{label}", request=ref(component), response=response)
        operation(f"/{resource}/{{id}}/", "delete", f"删除{label}", code=204)

    for resource, label, filters in (
        ("detections", "检测项", {"task_id": ID, "kind": TEXT, "enabled": BOOLEAN}),
        ("observations", "已观测对象", {"task_id": ID, "detection_id": ID, "generation": INTEGER}),
        ("events", "事件记录", {"task_id": ID, "detection_id": ID, "event_type": choice(UpdateEvent.Type.values),
                              "source": choice(MonitorTask.Source.values), "kind": choice(Detection.Kind.values)}),
        ("deliveries", "投递记录", {"task_id": ID, "event_id": UUID, "channel_id": ID,
                                  "status": choice(Delivery.Status.values)}),
        ("queue-records", "队列记录", {"batch_id": UUID, "task_id": ID, "delivery_id": ID, "channel_id": ID,
                                     "kind": choice(QueueRecord.Kind.values), "status": choice(QueueRecord.Status.values)}),
    ):
        schema = {"events": "Event", "deliveries": "Delivery", "queue-records": "QueueRecord"}.get(resource)
        response = ref(schema) if schema else DETAIL
        operation(f"/{resource}/", "get", f"查询{label}", paginated=True, filters=filters.items(), response=response)
        operation(f"/{resource}/{{id}}/", "get", f"查看{label}", response=response)
    paths["/queue-records/"]["get"]["description"] = (
        "按异步响应返回的 batch_id 查询本次受理项。读取全部分页并对照回执中的队列记录 ID。"
        "GitHub 限流延期时，记录保持 pending，result 提供等待原因，available_at 提供最早可执行时间。"
        "空结果无法确认执行完成。所有受理项进入终态后，分别报告成功、失败与取消。"
    )
    operation("/channels/{id}/test/", "post", "排队测试通知", code=202, response=ref("DeliveryQueued"))
    operation("/channels/{id}/default/", "post", "设为全局默认通道")
    operation("/channels/{id}/default/", "delete", "清除全局默认通道", code=204)
    operation("/proxies/{id}/test/", "post", "测试代理连通性")
    operation("/llm-providers/", "get", "查询 LLM 接入", paginated=True, response=ref("LLMProvider"),
              filters=(("id", ID), ("alias", provider_fields["alias"]), ("enabled", BOOLEAN)))
    operation("/llm-providers/", "post", "创建 OpenAI-compatible 接入", code=201,
              request=ref("LLMProviderCreate"), response=ref("LLMProvider"))
    operation("/llm-providers/{id}/", "get", "查看 LLM 接入", response=ref("LLMProvider"))
    operation("/llm-providers/{id}/", "patch", "修改或启停 LLM 接入",
              request=ref("LLMProviderPatch"), response=ref("LLMProvider"))
    operation("/llm-providers/{id}/", "delete", "删除 LLM 接入，被未删除任务引用时返回 409", code=204)
    paths["/llm-providers/{id}/"]["delete"]["description"] = "仅被已删除任务引用时，解除这些绑定并保留历史。"
    discover_path = "/llm-providers/discover-models/"
    saved_models_path = "/llm-providers/{id}/models/"
    operation(discover_path, "post", "查询尚未保存的接入可用模型",
              request=ref("LLMDiscoverModels"), response=ref("LLMModelList"))
    paths[discover_path]["post"]["description"] = "需要 add_llmprovider 权限。只请求模型列表，保存接入前即可查询。"
    operation(saved_models_path, "post", "查询已保存接入的可用模型",
              request=ref("LLMDiscoverOverrides"), response=ref("LLMModelList"))
    saved_models = paths[saved_models_path]["post"]
    saved_models["requestBody"]["required"] = False
    saved_models["description"] = (
        "需要 change_llmprovider 权限。空请求或省略字段使用已保存值。覆盖值仅用于本次查询，"
        "空 api_key 表示无认证，proxy 为 null 表示直连。"
    )
    operation("/llm-providers/{id}/test/", "post", "实际调用模型生成短文本", response=ref("LLMTestResult"))
    for model_path in (discover_path, saved_models_path, "/llm-providers/{id}/test/"):
        for failure_code, description in (("502", "上游调用失败，包含模型 API 认证失败"), ("504", "上游模型请求超时")):
            paths[model_path]["post"]["responses"][failure_code] = {
                "description": description, "content": {"application/json": {"schema": ref("LLMTestError")}},
            }
    operation("/detections/{id}/rebaseline/", "post", "重建检测项基线")
    operation("/deliveries/{id}/retry/", "post", "排队补发失败通知", code=202, response=ref("DeliveryQueued"))
    operation("/overview/", "get", "查看运行概览")
    return {
        "openapi": "3.0.3", "info": {"title": "Release Sentinel 管理 API", "version": "v1"},
        "servers": [{"url": "/api/v1"}], "security": [{"BearerAuth": []}], "paths": paths,
        "components": {"securitySchemes": {"BearerAuth": {"type": "http", "scheme": "bearer"}}, "schemas": schemas},
    }


@require_safe
def openapi(request):
    return JsonResponse(build_schema(), json_dumps_params={"ensure_ascii": False, "indent": 2})
