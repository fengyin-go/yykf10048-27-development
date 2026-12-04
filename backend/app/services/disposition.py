"""无去向处置领域服务：重试耗尽且去向缺失的死信在此开单，死信队列凭单接手。

业务约定：
- 阻塞原因分别记载：目标队列为空记「未配置去向」，目标队列积压已满记「目标暂满」。
- 处置单全程保留原耗尽次数与失败详情；空态（未配置去向）下失败详情仍参与
  生成领用证据，作为后续接收的凭据。
- 值班送出每轮耗尽只允许一次：旧接收端断线后补录其他去向也不能重发。
- 确认接收必须交回原领用证据，且并发确认两个去向时只允许一个队列恢复该
  耗尽轮次（去向唯一）。
- 接收结果在处置单事务提交后回写：占用接收队列容量、办结死信待办、回写重试待办。
"""
from __future__ import annotations

import hashlib
from typing import Any

from app.services.base import BaseModuleService
from app.store import store

REASON_NO_TARGET = "未配置去向"
REASON_QUEUE_FULL = "目标暂满"


class DispositionService(BaseModuleService):
    MODULE = "disposition"
    ENTITY = "无去向处置单"
    OPERATION_TERM = "确认接收"
    ACTION_HOLD = None
    LIST_FIELDS = ["处置单号", "死信编号", "重试编号", "目标队列", "阻塞原因",
                   "耗尽次数", "失败详情", "接收队列", "负责人", "附注"]
    REQUIRED_FIELDS = ["死信编号"]
    STATUS_ORDER = ["待配置", "待容量", "待确认", "已作废", "已受理"]
    TERMINAL_STATUSES = ("已受理", "已作废")
    ACTION_RULES = {"补录候选": "待配置", "值班送出": "待确认",
                    "确认接收": "已受理", "撤回记录": "已作废"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    # ---------- 登记：按死信开立处置单 ----------

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = [
            field for field in self.REQUIRED_FIELDS
            if not str(values.get(field) or "").strip()
        ]
        if missing:
            return None, missing
        dead_no = str(values.get("死信编号") or "").strip()
        rows = store.rows(self.MODULE)
        if any(
            str(row.get("死信编号", "")) == dead_no
            and row.get("status") not in self.TERMINAL_STATUSES
            for row in rows
        ):
            return None, [f"死信{dead_no}已有在办处置单"]
        entry = {"id": max((int(row.get("id", 0)) for row in rows), default=0) + 1}
        entry.update({field: values.get(field) for field in self.LIST_FIELDS})
        # 保留原耗尽次数与失败详情：优先从死信记录复制，之后任何环节都不改写。
        dead = self._dead_row(dead_no)
        if dead is not None:
            entry["耗尽次数"] = str(dead.get("重投次数", ""))
            entry["失败详情"] = str(dead.get("失败原因", ""))
        else:
            entry["耗尽次数"] = str(values.get("耗尽次数") or "")
            entry["失败详情"] = str(values.get("失败详情") or "")
        if not str(entry.get("处置单号") or "").strip():
            entry["处置单号"] = f"ND-{entry['id']:04d}"
        entry["候选队列"] = []
        entry["发出队列"] = ""
        entry["领用证据"] = ""
        entry["接收队列"] = ""
        # 未配置去向与目标暂满分别记载。
        target = str(entry.get("目标队列") or "").strip()
        if not target:
            entry["阻塞原因"] = REASON_NO_TARGET
            entry["status"] = "待配置"
        elif self._queue_full(target):
            entry["阻塞原因"] = REASON_QUEUE_FULL
            entry["status"] = "待容量"
        else:
            entry["阻塞原因"] = ""
            entry["status"] = "待容量"
        entry["pending"] = True
        entry["abnormal"] = False
        rows.append(entry)
        self.after_create(entry)
        return entry, []

    # ---------- 动作：补录候选 / 值班送出 / 确认接收 / 撤回 ----------

    def run_action(self, entry_id: int, action: str, remark: str | None = None):
        with store.edit(self.MODULE):
            entry, message = self._run_action(entry_id, action, remark)
        # 跨模块回写必须在本模块事务提交后分开执行（store.edit 只持久化本模块）。
        if entry is not None and action == "确认接收" and entry.get("status") == "已受理":
            self._writeback_receipt(entry)
        return entry, message

    def _run_action(self, entry_id: int, action: str, remark: str | None = None):
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        if action == "补录候选":
            return self._supplement(entry, remark)
        if action == "值班送出":
            return self._dispatch(entry, remark)
        if action == "确认接收":
            return self._confirm(entry, remark)
        if action == "撤回记录":
            entry["status"] = "已作废"
            entry["pending"] = False
            entry["abnormal"] = True
            self.after_action(entry, action)
            return entry, f"{self.ENTITY}已{action}"
        return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

    def _supplement(self, entry: dict[str, Any], remark: str | None):
        """管理员补录候选队列；已办结不可补，补录不影响已发出的事实。"""
        if entry.get("status") in self.TERMINAL_STATUSES:
            return None, f"{entry['处置单号']}已办结，无法补录候选队列"
        names = [
            name.strip()
            for name in str(remark or "").replace("，", ",").split(",")
            if name.strip()
        ]
        if not names:
            return None, "缺少候选队列，无法补录"
        added = [name for name in names if name not in entry["候选队列"]]
        entry["候选队列"].extend(added)
        if not added:
            return None, "候选队列已存在，无需重复补录"
        return entry, f"已补录候选队列：{'、'.join(added)}"

    def _dispatch(self, entry: dict[str, Any], remark: str | None):
        """值班送出：每轮耗尽只允许发出一次，目标暂满时保持待容量并分别记载。"""
        if entry.get("status") in self.TERMINAL_STATUSES:
            return None, f"{entry['处置单号']}已办结，无法送出"
        if entry.get("发出队列"):
            return None, f"本轮已发往{entry['发出队列']}，补上其他去向也不能重发"
        target = str(remark or "").strip() or str(entry.get("目标队列") or "").strip()
        if not target and entry["候选队列"]:
            target = entry["候选队列"][0]
        if not target:
            return None, "没有可用去向，请先补录候选队列"
        if target != str(entry.get("目标队列") or "").strip() and target not in entry["候选队列"]:
            return None, f"{target}不在候选去向中，请先补录"
        if self._queue_full(target):
            entry["阻塞原因"] = REASON_QUEUE_FULL
            entry["status"] = "待容量"
            return None, f"目标队列{target}暂满，待容量空出后再送"
        entry["发出队列"] = target
        entry["领用证据"] = self.evidence_of(entry, target)
        entry["status"] = "待确认"
        return entry, f"已送往{target}，等待接收确认"

    def _confirm(self, entry: dict[str, Any], remark: str | None):
        """确认接收：凭原领用证据受理，并发确认只允许一个队列恢复该耗尽轮次。"""
        if entry.get("status") == "已受理":
            return None, f"该耗尽轮次已由{entry['接收队列']}受理，去向唯一，不能重复确认"
        if entry.get("status") == "已作废":
            return None, f"{entry['处置单号']}已作废，无法确认接收"
        if entry.get("status") != "待确认":
            return None, "尚未送出，无法确认接收"
        queue, _, evidence = str(remark or "").partition("|")
        queue = queue.strip() or entry["发出队列"]
        evidence = evidence.strip()
        if queue != entry["发出队列"]:
            return None, f"{queue}不是本轮发出队列，去向须唯一"
        if not evidence:
            return None, "缺少领用证据，无法核验"
        if evidence != entry["领用证据"]:
            return None, "领用证据不符，无法核验"
        entry["接收队列"] = queue
        entry["status"] = "已受理"
        entry["pending"] = False
        self.after_action(entry, "确认接收")
        return entry, f"{entry['死信编号']}已由{queue}受理"

    # ---------- 查询：按原编号接续办理 ----------

    def result_for(self, dead_no: str) -> dict[str, Any] | None:
        """按原编号（死信编号）查最新办理结果，覆盖待配置/待容量/已受理情形。"""
        rows = [
            row for row in store.rows(self.MODULE)
            if str(row.get("死信编号", "")) == str(dead_no)
        ]
        return max(rows, key=lambda row: int(row.get("id", 0)), default=None)

    @staticmethod
    def evidence_of(entry: dict[str, Any], queue: str) -> str:
        """领用证据由处置单号、死信编号、失败详情与接收队列派生：
        空态下原失败详情仍作为后续接收的凭据。"""
        raw = "|".join([
            str(entry.get("处置单号", "")),
            str(entry.get("死信编号", "")),
            str(entry.get("失败详情", "")),
            queue,
        ])
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]

    # ---------- 回写：容量、死信、重试待办 ----------

    def _writeback_receipt(self, entry: dict[str, Any]) -> None:
        queue = str(entry.get("接收队列") or "")
        dead_no = str(entry.get("死信编号") or "")
        ticket = str(entry.get("处置单号") or "")
        with store.edit("queue"):
            row = self._queue_row(queue)
            if row is not None:
                try:
                    row["当前积压"] = str(int(str(row.get("当前积压") or "0")) + 1)
                except ValueError:
                    pass
        # 死信队列凭单接手：办结死信待办，但原重投次数与失败原因保持不动。
        with store.edit("deadletter"):
            dead = self._dead_row(dead_no)
            if dead is not None:
                dead["pending"] = False
                dead["附注"] = f"处置单{ticket}受理，去向{queue}"
        # 接收结果回写重试待办：补上唯一去向并办结该待办。
        retry_id = str(entry.get("重试编号") or "").strip()
        if retry_id:
            with store.edit("retry"):
                retry = next(
                    (row for row in store.rows("retry") if str(row.get("id")) == retry_id),
                    None,
                )
                if retry is not None:
                    retry["死信去向"] = queue
                    retry["最近处置"] = f"{dead_no}→{queue}已受理"
                    retry["pending"] = False

    # ---------- 工具 ----------

    @staticmethod
    def _dead_row(dead_no: str) -> dict[str, Any] | None:
        return next(
            (row for row in store.rows("deadletter") if str(row.get("死信编号", "")) == dead_no),
            None,
        )

    @staticmethod
    def _queue_row(name: str) -> dict[str, Any] | None:
        return next(
            (row for row in store.rows("queue") if str(row.get("队列名称", "")).strip() == name),
            None,
        )

    def _queue_full(self, name: str) -> bool:
        row = self._queue_row(name)
        if row is None:
            return False
        try:
            return int(str(row.get("当前积压") or "0")) >= int(str(row.get("最大长度") or "0"))
        except ValueError:
            return False
