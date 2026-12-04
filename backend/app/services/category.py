"""意图分类领域服务：管理客服意图类别，关联关键词集，用作 TF-IDF 分类的标签类别。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class CategoryService(BaseModuleService):
    MODULE = "category"
    ENTITY = "意图类别"
    OPERATION_TERM = "启用类别"
    ACTION_HOLD = None
    LIST_FIELDS = ["类别名称", "关键词集", "优先级", "启用状态", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["类别名称", "关键词集", "优先级"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"启用类别": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = [f for f in self.REQUIRED_FIELDS if not str(values.get(f) or "").strip()]
        if missing:
            return None, missing
        rows = store.rows(self.MODULE)
        entry = {"id": max((int(row.get("id", 0)) for row in rows), default=0) + 1}
        entry.update({field: values.get(field) for field in self.LIST_FIELDS})
        entry["启用状态"] = entry.get("启用状态", "未启用")
        entry["优先级"] = entry.get("优先级", "0")
        entry["登记编号"] = entry.get("登记编号") or f"CATE-{entry['id']:04d}"
        entry["status"] = self.STATUS_ORDER[0]
        entry["pending"] = True
        entry["abnormal"] = False
        rows.append(entry)
        return entry, []

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在"
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不在可执行范围内"

        if action == "启用类别":
            entry["启用状态"] = "已启用"
            entry["status"] = "已确认"
            entry["pending"] = False
            return entry, f"{self.ENTITY}「{entry.get('类别名称')}」已启用"

        entry["status"] = target
        entry["pending"] = target not in ("已确认", self.STATUS_ORDER[-1])
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        return entry, f"{self.ENTITY}已{action}"

    def get_enabled_categories(self) -> list[dict[str, Any]]:
        """获取所有启用的类别，供 TF-IDF 分类使用。"""
        return [
            row for row in store.rows(self.MODULE)
            if row.get("status") == "已确认" and row.get("启用状态") == "已启用"
        ]

    @staticmethod
    def catalog_version() -> str:
        """当前主题目录版本：随已启用类别集合变化，无可用主题时为空目录版本。

        同一笔咨询先后两次处理（如无主题受理与补齐主题后补算）凭版本号区分
        各自使用的主题目录。
        """
        enabled = [
            row for row in store.rows("category")
            if row.get("status") == "已确认" and row.get("启用状态") == "已启用"
        ]
        if not enabled:
            return "CATV-0000"
        max_id = max(int(row.get("id", 0)) for row in enabled)
        return f"CATV-{len(enabled):02d}-{max_id:04d}"