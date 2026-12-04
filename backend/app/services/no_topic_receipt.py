"""无主题办理回执领域服务：无可用主题时登记人工办理并独立收尾。

咨询在没有任何可用主题（意图类别未启用）时转入人工办理：客服登记原咨询后
领取回执、提交人工办理类别；管理员补齐主题后可对同一笔旧咨询补算，人工结论
与模型判断分列保留，两次处理各自记录主题目录版本。
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from app.services.base import BaseModuleService
from app.store import store


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")


class NoTopicReceiptService(BaseModuleService):
    MODULE = "no_topic_receipt"
    ENTITY = "办理回执"
    OPERATION_TERM = "提交办理"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "咨询编号", "原咨询文本", "受理人", "人工办理类别", "主题目录版本",
        "回执编号", "关联复核编号", "模型补充分类", "模型补充分数",
        "负责人", "生效版本", "备注说明",
    ]
    REQUIRED_FIELDS = ["咨询编号", "原咨询文本", "受理人"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {
        "领取办理": "待确认",
        "提交办理": "已确认",
        "提交确认": "待确认",
        "撤回记录": "已撤回",
        "补算预测": None,  # 补算不改变办理状态，只补写模型判断
    }
    NEGATIVE_ACTIONS = ["撤回记录"]

    # ---- 登记与幂等 ----

    @staticmethod
    def find_open_receipt(inquiry_no: str) -> dict[str, Any] | None:
        """同一笔咨询的有效回执（未撤回），用于幂等与冲突判断。"""
        return next(
            (row for row in store.rows("no_topic_receipt")
             if row.get("咨询编号") == inquiry_no and row.get("status") != "已撤回"),
            None,
        )

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = [f for f in self.REQUIRED_FIELDS if not str(values.get(f) or "").strip()]
        if missing:
            return None, missing
        inquiry_no = str(values.get("咨询编号", "")).strip()
        # 幂等：同一笔咨询已存在有效回执时返回原回执，
        # 回包中断后的刷新或重试不会新增有效待办；
        # 原回执上留空的字段（如人工办理类别）按本次提交补填，已有内容不覆盖。
        existing = self.find_open_receipt(inquiry_no)
        if existing is not None:
            for field in ("人工办理类别", "受理人", "原咨询文本", "关联复核编号"):
                if not str(existing.get(field) or "").strip() and str(values.get(field) or "").strip():
                    existing[field] = values[field]
            return existing, []
        rows = store.rows(self.MODULE)
        entry = {"id": max((int(row.get("id", 0)) for row in rows), default=0) + 1}
        entry.update({field: values.get(field) for field in self.LIST_FIELDS})
        entry["回执编号"] = entry.get("回执编号") or f"NOTO-{entry['id']:04d}"
        entry["主题目录版本"] = entry.get("主题目录版本") or self._current_catalog_version()
        entry["模型补充分类"] = entry.get("模型补充分类") or ""
        entry["模型补充分数"] = entry.get("模型补充分数") or ""
        entry["status"] = self.STATUS_ORDER[0]
        entry["pending"] = True
        entry["abnormal"] = False
        rows.append(entry)
        return entry, []

    @staticmethod
    def _current_catalog_version() -> str:
        from app.services.category import CategoryService
        return CategoryService.catalog_version()

    # ---- 动作 ----

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        """本模块状态修改与跨模块联动（复核确认、补算预测记录）分开提交。"""
        with store.edit(self.MODULE):
            entry, msg = self._run_action_core(entry_id, action)
        if entry is None:
            return None, msg
        if action == "提交办理":
            self._confirm_linked_review(entry)
        elif action == "补算预测":
            entry, msg = self._recompute(entry)
        return entry, msg

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        return self._run_action_core(entry_id, action)

    def _run_action_core(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        if action not in self.ACTION_RULES:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

        if action == "提交办理":
            return self._submit(entry)
        if action == "补算预测":
            # 实际补算在 edit 上下文外执行，这里只做状态检查
            if entry.get("status") == "已撤回":
                return None, f"{self.ENTITY} {entry.get('回执编号')} 已撤回，不能补算"
            return entry, "补算预测"

        target = self.ACTION_RULES[action]
        entry["status"] = target
        entry["pending"] = target not in ("已确认", self.STATUS_ORDER[-1])
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        return entry, f"{self.ENTITY}已{action}"

    def _submit(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        """提交人工办理：确认须唯一，已受理的回执可由受理人完成。"""
        if entry.get("status") == "已确认":
            return None, f"{self.ENTITY} {entry.get('回执编号')} 已确认，请勿重复提交"
        if entry.get("status") == "已撤回":
            return None, f"{self.ENTITY} {entry.get('回执编号')} 已撤回，不能提交"
        if not str(entry.get("人工办理类别") or "").strip():
            return None, "缺少人工办理类别，无法提交办理"
        inquiry_no = entry.get("咨询编号", "")
        # 确认唯一：同一笔咨询只允许一条已确认的人工结论
        for row in store.rows("no_topic_receipt"):
            if (row["id"] != entry["id"] and row.get("咨询编号") == inquiry_no
                    and row.get("status") == "已确认"):
                return None, (
                    f"咨询{inquiry_no}已由回执{row.get('回执编号')}确认，"
                    "实际确认须唯一，本次提交被拒绝"
                )
        for row in store.rows("human_review"):
            if row.get("咨询编号") != inquiry_no or row.get("status") != "已确认":
                continue
            if row.get("登记编号") == entry.get("关联复核编号"):
                # 关联复核与本回执属同一结论链：结论一致允许回执补齐确认，不一致拒绝
                linked = row.get("人工判定", "")
                if linked and linked != entry.get("人工办理类别"):
                    return None, (
                        f"咨询{inquiry_no}的关联复核{row.get('登记编号')}已确认"
                        f"「{linked}」，与本次提交不一致，实际确认须唯一"
                    )
                continue
            return None, (
                f"咨询{inquiry_no}已由复核{row.get('登记编号')}确认，"
                "实际确认须唯一，本次提交被拒绝"
            )
        entry["status"] = "已确认"
        entry["pending"] = False
        entry["abnormal"] = False
        return entry, (
            f"{self.ENTITY} {entry.get('回执编号')} 已确认人工结论"
            f"「{entry.get('人工办理类别')}」（受理人：{entry.get('受理人')}）"
        )

    # ---- 跨模块联动 ----

    def _confirm_linked_review(self, entry: dict[str, Any]) -> None:
        """确认回执时联动确认关联的人工复核，保留手工来历并回流训练样本。"""
        review_no = entry.get("关联复核编号", "")
        if not review_no:
            return
        from app.services.human_review import HumanReviewService
        review = next(
            (row for row in store.rows("human_review")
             if row.get("登记编号") == review_no),
            None,
        )
        if review is None or review.get("status") == "已确认":
            return
        svc = HumanReviewService()
        with store.edit("human_review"):
            target = next(
                (row for row in store.rows("human_review")
                 if row.get("登记编号") == review_no),
                None,
            )
            if target is None or target.get("status") == "已确认":
                return
            target["人工判定"] = entry.get("人工办理类别", "")
            target["复核人"] = entry.get("受理人", "")
            target["修正原因"] = target.get("修正原因") or "无可用主题人工办理"
            target["status"] = "已确认"
            target["pending"] = False
            target["abnormal"] = target["人工判定"] != target.get("原预测分类")
            review = dict(target)
        if review.get("人工判定") != review.get("原预测分类"):
            svc._feedback_to_label_training(review)

    def _recompute(self, entry: dict[str, Any]) -> tuple[dict[str, Any], str]:
        """管理员补齐主题后补算同一笔旧咨询。

        补算使用当前主题目录（与受理时版本分列记录），只补写模型判断，
        不更写既有人工结论；仍无可用主题时保持空态。
        """
        from app.services.intent_predict import IntentPredictService
        inquiry_no = entry.get("咨询编号", "")
        text = entry.get("原咨询文本", "")
        result = IntentPredictService().predict_intent(text)
        version = result.get("主题目录版本", "")
        human_confirmed = entry.get("status") == "已确认"

        # 新建一条补算预测记录（同一咨询、不同目录版本），人工已确认时仅供比对
        with store.edit("intent_predict"):
            pred_rows = store.rows("intent_predict")
            pred_id = max((int(row.get("id", 0)) for row in pred_rows), default=0) + 1
            is_empty = result.get("空态", False)
            pred_rows.append({
                "id": pred_id,
                "原始咨询": text,
                "预测分类": "" if is_empty else str(result.get("预测分类") or ""),
                "置信度分数": "" if is_empty else str(result.get("置信度分数") or ""),
                "预测时间": _now(),
                "咨询编号": inquiry_no,
                "登记编号": f"INTE-{pred_id:04d}",
                "负责人": entry.get("受理人", ""),
                "生效版本": version,
                "备注说明": (
                    f"补算预测 咨询{inquiry_no} 回执{entry.get('回执编号')} 目录{version}"
                    + (" | 空态：仍无可用主题，未得出候选" if is_empty else "")
                    + (" | 人工结论已确认，仅供比对" if human_confirmed else "")
                ),
                "status": "草稿",
                "pending": not human_confirmed,
                "abnormal": False,
            })

        # 回执只补写模型判断，人工办理类别保持手工来历不变
        with store.edit(self.MODULE):
            target = store.find(self.MODULE, entry["id"])
            if target is None:
                return entry, "回执已归档，补算结果仅写入预测记录"
            if is_empty:
                target["模型补充分类"] = ""
                target["模型补充分数"] = ""
            else:
                target["模型补充分类"] = str(result.get("预测分类") or "")
                target["模型补充分数"] = str(result.get("置信度分数") or "")
            target["生效版本"] = version
            entry = target

        if is_empty:
            return entry, (
                f"补算完成：仍无可用主题（目录{version}），本次为空态，"
                "未得出候选，等待管理员补齐主题"
            )
        return entry, (
            f"补算完成：模型建议「{entry['模型补充分类']}」"
            f"（分数{entry['模型补充分数']}，目录{version}），"
            f"人工结论「{entry.get('人工办理类别')}」保留不变"
        )

    # ---- 办理总览 ----

    @staticmethod
    def handling_overview(inquiry_no: str) -> dict[str, Any]:
        """按咨询编号汇总办理状态：等待中的待办、确认唯一性与下一步办理。"""
        receipts = [
            row for row in store.rows("no_topic_receipt")
            if row.get("咨询编号") == inquiry_no
        ]
        reviews = [
            row for row in store.rows("human_review")
            if row.get("咨询编号") == inquiry_no
        ]
        predictions = [
            row for row in store.rows("intent_predict")
            if row.get("咨询编号") == inquiry_no
        ]
        open_receipt = next(
            (row for row in receipts if row.get("status") in ("草稿", "待确认")), None
        )
        confirmed_receipt = next(
            (row for row in receipts if row.get("status") == "已确认"), None
        )
        confirmed_review = next(
            (row for row in reviews if row.get("status") == "已确认"), None
        )
        latest_prediction = predictions[-1] if predictions else None
        model_proposal = (
            latest_prediction.get("预测分类")
            if latest_prediction and latest_prediction.get("预测分类")
            else None
        )
        waiting = [
            {
                "类型": "办理回执",
                "编号": row.get("回执编号"),
                "状态": row.get("status"),
                "受理人": row.get("受理人"),
            }
            for row in receipts
            if row.get("status") in ("草稿", "待确认")
        ] + [
            {
                "类型": "人工复核",
                "编号": row.get("登记编号"),
                "状态": row.get("status"),
                "受理人": row.get("复核人") or row.get("负责人"),
            }
            for row in reviews
            if row.get("status") in ("草稿", "待确认")
        ]

        # 冲突说明：已受理的人工办理与新模型提议如何衔接
        if confirmed_receipt or confirmed_review:
            source = confirmed_receipt or confirmed_review
            decision = (
                confirmed_receipt and confirmed_receipt.get("人工办理类别")
            ) or (confirmed_review and confirmed_review.get("人工判定"))
            note = (
                f"咨询{inquiry_no}已完成人工确认（结论「{decision}」，"
                f"来源{source.get('回执编号') or source.get('登记编号')}），"
                "手工来历已保留，重复预测不更写人工结果"
            )
        elif open_receipt is not None:
            acceptor = open_receipt.get("受理人", "")
            chosen = open_receipt.get("人工办理类别", "")
            receipt_no = open_receipt.get("回执编号")
            if model_proposal and model_proposal != chosen:
                note = (
                    f"{acceptor}已受理咨询{inquiry_no}的人工办理（回执{receipt_no}，"
                    f"已选「{chosen}」），仍可完成提交；模型新提议「{model_proposal}」"
                    "已记录为候选，确认须唯一，办结前其他人不能重复确认；"
                    "如需改按新提议办理，请先由受理人撤回或确认当前办理后再交接"
                )
            else:
                note = (
                    f"{acceptor}已受理咨询{inquiry_no}的人工办理（回执{receipt_no}），"
                    "可继续完成提交，确认后该笔咨询办结"
                )
        else:
            note = f"咨询{inquiry_no}暂无受理中的人工办理，可领取办理"

        # 下一步办理：采纳结论后按转接路由推送
        adopted = (
            (confirmed_receipt or {}).get("人工办理类别")
            or (confirmed_review or {}).get("人工判定")
            or (open_receipt or {}).get("人工办理类别")
            or model_proposal
        )
        next_step = None
        if adopted:
            from app.services.routing import RoutingService
            route = RoutingService().route_to_agent(adopted)
            next_step = {
                "采纳类别": adopted,
                "目标坐席": route.get("目标坐席") if route else None,
                "说明": (
                    f"采纳「{adopted}」后推给坐席{route['目标坐席']}"
                    if route else f"采纳「{adopted}」后暂无匹配路由，需管理员配置"
                ),
            }

        return {
            "咨询编号": inquiry_no,
            "回执": receipts,
            "复核": reviews,
            "预测": predictions,
            "等待中": waiting,
            "模型新提议": model_proposal,
            "确认唯一": confirmed_receipt is None and confirmed_review is None,
            "说明": note,
            "下一步": next_step,
        }
