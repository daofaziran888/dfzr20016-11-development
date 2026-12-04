"""人工复核领域服务：低置信度预测转人工判定，修正结果回流到分类反馈训练。"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class HumanReviewService(BaseModuleService):
    MODULE = "human_review"
    ENTITY = "复核记录"
    OPERATION_TERM = "提交复核"
    ACTION_HOLD = None
    LIST_FIELDS = ["原预测分类", "人工判定", "修正原因", "复核人", "咨询编号", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["原预测分类", "人工判定", "修正原因"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"提交复核": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        entry, missing = super()._create_entry(values)
        if entry is not None:
            entry["咨询编号"] = entry.get("咨询编号") or ""
            entry["登记编号"] = entry.get("登记编号") or f"HUMA-{entry['id']:04d}"
        return entry, missing

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        """重写 run_action，将本模块修改与跨模块反馈分开。"""
        with store.edit(self.MODULE):
            entry, msg = self._run_action_core(entry_id, action)
        if entry and action == "提交复核" and entry.get("人工判定") != entry.get("原预测分类"):
            self._feedback_to_label_training(entry)
        return entry, msg

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        return self._run_action_core(entry_id, action)

    def _run_action_core(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在"
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不在可执行范围内"

        if action == "提交复核":
            inquiry_no = entry.get("咨询编号", "")
            if inquiry_no:
                # 确认唯一：同一笔咨询已有已确认人工结论时不得重复确认
                for row in store.rows("no_topic_receipt"):
                    if (row.get("咨询编号") == inquiry_no
                            and row.get("status") == "已确认"):
                        return None, (
                            f"咨询{inquiry_no}已由回执{row.get('回执编号')}确认，"
                            "实际确认须唯一，本次复核提交被拒绝"
                        )
                for row in store.rows("human_review"):
                    if (row["id"] != entry["id"]
                            and row.get("咨询编号") == inquiry_no
                            and row.get("status") == "已确认"):
                        return None, (
                            f"咨询{inquiry_no}已由复核{row.get('登记编号')}确认，"
                            "实际确认须唯一，本次复核提交被拒绝"
                        )
            if entry.get("人工判定") != entry.get("原预测分类"):
                entry["abnormal"] = True
            else:
                entry["abnormal"] = False
            entry["复核人"] = entry.get("复核人") or entry.get("负责人", "系统")
            entry["status"] = "已确认"
            entry["pending"] = False
            return entry, f"{self.ENTITY}已{action}"

        entry["status"] = target
        entry["pending"] = target not in ("已确认", self.STATUS_ORDER[-1])
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        return entry, f"{self.ENTITY}已{action}"

    def _feedback_to_label_training(self, review: dict[str, Any]) -> None:
        """复核修正结果回流到标注工具（在 edit 上下文外）。"""
        with store.edit("label_tool"):
            label_rows = store.rows("label_tool")
            label_id = max((int(row.get("id", 0)) for row in label_rows), default=0) + 1
            now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
            label_rows.append({
                "id": label_id,
                "原始文本": review.get("修正原因", ""),
                "标注类别": review.get("人工判定", ""),
                "标注人员": review.get("复核人", "系统反馈"),
                "标注日期": now,
                "登记编号": f"LABE-{label_id:04d}",
                "负责人": review.get("负责人", ""),
                "生效版本": review.get("生效版本", "v1.0"),
                "备注说明": f"来源：复核修正 HUMA-{review['id']:04d}",
                "status": "草稿",
                "pending": True,
                "abnormal": False,
            })