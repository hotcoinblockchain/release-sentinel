OPERATOR_GROUP = "Release Sentinel 运维操作员"
READ_ONLY_GROUP = "Release Sentinel 只读用户"

VIEW_PERMISSIONS = (
    "view_monitortask",
    "view_detection",
    "view_observedobject",
    "view_updateevent",
    "view_delivery",
    "view_workerheartbeat",
)
OVERVIEW_PERMISSIONS = tuple(f"monitoring.{name}" for name in VIEW_PERMISSIONS)
GROUP_PERMISSIONS = {
    OPERATOR_GROUP: (*VIEW_PERMISSIONS, "operate_monitortask", "retry_delivery"),
    READ_ONLY_GROUP: VIEW_PERMISSIONS,
}
