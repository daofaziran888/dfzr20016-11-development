"""咨询登记领域服务：受理客服咨询，自动触发意图预测，启动全链路处理。"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class InquiryService(BaseModuleService):
    MODULE = "inquiry"
    ENTITY = "咨询记录"
    OPERATION_TERM = "登记咨询"
    ACTION_HOLD = None
    LIST_FIELDS = ["用户编号", "咨询内容", "咨询渠道", "登记时间", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["用户编号", "咨询内容", "咨询渠道"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"登记咨询": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        """重写 create_entry，将登记动作放在 edit 上下文内，将跨模块预测放在上下文外。"""
        with store.edit(self.MODULE):
            entry, missing = self._create_entry_core(values)
        if entry and not missing:
            self._auto_predict(entry)
        return entry, missing

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        return self._create_entry_core(values)

    def _create_entry_core(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = [f for f in self.REQUIRED_FIELDS if not str(values.get(f) or "").strip()]
        if missing:
            return None, missing
        rows = store.rows(self.MODULE)
        entry = {"id": max((int(row.get("id", 0)) for row in rows), default=0) + 1}
        entry.update({field: values.get(field) for field in self.LIST_FIELDS})
        entry["登记时间"] = entry.get("登记时间") or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
        entry["登记编号"] = entry.get("登记编号") or f"INQU-{entry['id']:04d}"
        entry["status"] = self.STATUS_ORDER[0]
        entry["pending"] = True
        entry["abnormal"] = False
        rows.append(entry)
        return entry, []

    def _auto_predict(self, inquiry: dict[str, Any]) -> None:
        """登记咨询后自动进行意图预测。在 edit 上下文外调用，可以安全修改其他模块。"""
        from app.services.intent_predict import IntentPredictService
        text = inquiry.get("咨询内容", "")
        if not text:
            return
        inquiry_no = inquiry.get("登记编号", "")

        # 幂等：同一笔咨询已生成过预测记录，刷新或重试不再新增有效待办
        if inquiry_no and any(
            row.get("咨询编号") == inquiry_no and row.get("status") != "已撤回"
            for row in store.rows("intent_predict")
        ):
            return

        predictor = IntentPredictService()
        result = predictor.predict_intent(text)
        is_empty = result.get("空态", False)
        needs_review = result.get("需人工复核", False)
        version = result.get("主题目录版本", "")
        # 空态时分类与分数留空，不用示例类别或零分主题补齐当次结果
        pred_text = "" if is_empty else str(result.get("预测分类") or "")
        pred_score = "" if is_empty else str(result.get("置信度分数") or "")

        # 创建意图预测记录
        with store.edit("intent_predict"):
            pred_rows = store.rows("intent_predict")
            pred_id = max((int(row.get("id", 0)) for row in pred_rows), default=0) + 1
            now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
            note = f"自动触发预测 咨询{inquiry_no} 目录{version}"
            if is_empty:
                note += " | 空态：无可用主题，未得出候选"
            elif needs_review:
                note += " | 需人工复核"
            pred_rows.append({
                "id": pred_id,
                "原始咨询": text,
                "预测分类": pred_text,
                "置信度分数": pred_score,
                "预测时间": now,
                "咨询编号": inquiry_no,
                "登记编号": f"INTE-{pred_id:04d}",
                "负责人": inquiry.get("负责人", ""),
                "生效版本": version or "v1.0",
                "备注说明": note,
                "status": "草稿",
                "pending": True,
                "abnormal": needs_review,
            })

        if is_empty:
            # 无可用主题：登记无主题办理回执，并从人工复核入口继续处理
            review = self._ensure_human_review(inquiry, "", "无可用主题转人工办理", version)
            self._ensure_no_topic_receipt(inquiry, version, review)
        elif needs_review:
            # 低置信度自动创建人工复核记录
            self._ensure_human_review(inquiry, pred_text, "低置信度自动转复核", version)

    def _ensure_human_review(
        self,
        inquiry: dict[str, Any],
        pred_text: str,
        reason: str,
        version: str,
    ) -> dict[str, Any]:
        """为咨询建立人工复核待办；同一咨询已有有效待办时直接返回，不重复新增。"""
        inquiry_no = inquiry.get("登记编号", "")
        existing = next(
            (row for row in store.rows("human_review")
             if row.get("咨询编号") == inquiry_no and row.get("status") in ("草稿", "待确认")),
            None,
        )
        if existing is not None:
            return existing
        with store.edit("human_review"):
            review_rows = store.rows("human_review")
            rev_id = max((int(row.get("id", 0)) for row in review_rows), default=0) + 1
            entry = {
                "id": rev_id,
                "原预测分类": pred_text,
                "人工判定": "",
                "修正原因": reason,
                "复核人": "",
                "咨询编号": inquiry_no,
                "登记编号": f"HUMA-{rev_id:04d}",
                "负责人": inquiry.get("负责人", ""),
                "生效版本": version or "v1.0",
                "备注说明": f"咨询{inquiry_no}{reason}",
                "status": "草稿",
                "pending": True,
                "abnormal": False,
            }
            review_rows.append(entry)
            return dict(entry)

    def _ensure_no_topic_receipt(
        self,
        inquiry: dict[str, Any],
        version: str,
        review: dict[str, Any],
    ) -> None:
        """为无可用主题的咨询登记办理回执；同一咨询已有时保持原回执。"""
        from app.services.no_topic_receipt import NoTopicReceiptService
        NoTopicReceiptService().create_entry({
            "咨询编号": inquiry.get("登记编号", ""),
            "原咨询文本": inquiry.get("咨询内容", ""),
            "受理人": inquiry.get("负责人", ""),
            "人工办理类别": "",
            "主题目录版本": version,
            "关联复核编号": review.get("登记编号", ""),
            "负责人": inquiry.get("负责人", ""),
            "生效版本": version,
            "备注说明": "无可用主题自动登记，待人工办理",
        })