# 无去向处置单场景测试：D27 未配置去向、D28 目标暂满（Q4 积压已满）。
import hashlib

import pytest

from app.store import store
from app.services import SERVICES

disposition = SERVICES["disposition"]
deadletter = SERVICES["deadletter"]
queue_svc = SERVICES["queue"]
retry_svc = SERVICES["retry"]

DEAD_NOS = {"D27", "D28", "D29"}
QUEUE_NAMES = {"Q1", "Q2", "Q3", "Q4", "Q9"}
RETRY_NAMES = {"策略D27", "策略D28"}


def _purge(module, field, values):
    with store.edit(module):
        rows = store.rows(module)
        rows[:] = [row for row in rows if str(row.get(field, "")) not in values]


@pytest.fixture(autouse=True)
def clean_scenario():
    _purge("disposition", "死信编号", DEAD_NOS)
    _purge("deadletter", "死信编号", DEAD_NOS)
    _purge("queue", "队列名称", QUEUE_NAMES)
    _purge("retry", "策略名称", RETRY_NAMES)
    yield


def make_dead(no, reason, retries):
    entry, missing = deadletter.create_entry({
        "死信编号": no, "原始队列": "Q0", "失败原因": reason,
        "重投次数": retries, "负责人": "值班员", "附注": "",
    })
    assert not missing and entry is not None
    return entry


def make_queue(name, max_len, backlog):
    entry, missing = queue_svc.create_entry({
        "队列名称": name, "最大长度": str(max_len), "当前积压": str(backlog),
        "消费速率": "1", "负责人": "", "附注": "",
    })
    assert not missing and entry is not None
    return entry


def make_retry(name):
    entry, missing = retry_svc.create_entry({
        "策略名称": name, "最大次数": "3", "退避间隔": "5s",
        "死信去向": "", "负责人": "", "附注": "",
    })
    assert not missing and entry is not None
    return entry


def open_ticket(dead_no, target="", retry_id=""):
    entry, missing = disposition.create_entry({
        "死信编号": dead_no, "目标队列": target, "重试编号": retry_id,
        "负责人": "值班员", "附注": "",
    })
    assert not missing and entry is not None
    return entry


class TestDisposition:
    def test_block_reasons_recorded_separately(self):
        """D27 未配置去向、D28 指向积压已满的 Q4，两种原因分别记载并可读到。"""
        make_dead("D27", "重试耗尽：目标队列未配置", "3")
        make_queue("Q4", 1, 1)
        make_dead("D28", "重试耗尽：等待重投", "2")

        t27 = open_ticket("D27")
        assert t27["阻塞原因"] == "未配置去向"
        assert t27["status"] == "待配置"

        t28 = open_ticket("D28", target="Q4")
        assert t28["阻塞原因"] == "目标暂满"
        assert t28["status"] == "待容量"

        assert disposition.result_for("D27")["阻塞原因"] == "未配置去向"
        assert disposition.result_for("D28")["阻塞原因"] == "目标暂满"

    def test_d27_single_destination_after_late_confirm(self):
        """D27：送出一次后断线，补另一去向不能重发；补交原领用证据后核到唯一去向。"""
        retry = make_retry("策略D27")
        make_dead("D27", "重试耗尽：目标队列未配置", "3")
        make_queue("Q1", 5, 0)
        make_queue("Q2", 5, 0)
        ticket = open_ticket("D27", retry_id=str(retry["id"]))
        tid = ticket["id"]
        # 开单即保留原耗尽次数与失败详情
        assert ticket["耗尽次数"] == "3"
        assert ticket["失败详情"] == "重试耗尽：目标队列未配置"

        # 管理员补两个候选队列
        entry, _ = disposition.run_action(tid, "补录候选", "Q1,Q2")
        assert entry["候选队列"] == ["Q1", "Q2"]

        # 值班端先送到 Q1：旧接收端实际发出一次任务后断线，接收确认迟到
        entry, _ = disposition.run_action(tid, "值班送出", "Q1")
        assert entry["status"] == "待确认"
        evidence = entry["领用证据"]
        assert evidence

        # 补上另一去向也不能重发 D27
        entry, _ = disposition.run_action(tid, "补录候选", "Q3")
        assert entry is not None
        entry, msg = disposition.run_action(tid, "值班送出", "Q3")
        assert entry is None and "不能重发" in msg
        entry, msg = disposition.run_action(tid, "值班送出", "Q2")
        assert entry is None and "不能重发" in msg

        # 并发确认另一个去向：只允许一个队列恢复该耗尽轮次
        entry, _ = disposition.run_action(tid, "确认接收", "Q2|伪造证据")
        assert entry is None

        # 旧接收端补交原领用证据 → 受理，唯一去向 Q1
        entry, _ = disposition.run_action(tid, "确认接收", f"Q1|{evidence}")
        assert entry["status"] == "已受理"
        assert entry["接收队列"] == "Q1"

        # 已受理后重复确认被拒
        entry, msg = disposition.run_action(tid, "确认接收", f"Q1|{evidence}")
        assert entry is None and "唯一" in msg

        # 按原编号核到唯一去向，原耗尽次数与失败详情一直保留
        result = disposition.result_for("D27")
        assert result["status"] == "已受理"
        assert result["接收队列"] == "Q1"
        assert result["耗尽次数"] == "3"
        assert result["失败详情"] == "重试耗尽：目标队列未配置"

        # 死信队列凭单接手：死信待办办结，原重投次数与失败原因未动
        dead = disposition._dead_row("D27")
        assert dead["pending"] is False
        assert "Q1" in dead["附注"]
        assert dead["重投次数"] == "3"
        assert dead["失败原因"] == "重试耗尽：目标队列未配置"

        # 接收结果回写重试待办，接收队列容量被占用
        retry_after = retry_svc.get_entry(retry["id"])
        assert retry_after["死信去向"] == "Q1"
        assert retry_after["pending"] is False
        assert disposition._queue_row("Q1")["当前积压"] == "1"

    def test_d28_not_blocked_and_receives_after_q4_frees(self):
        """D27 卡在待确认时 D28 不受阻塞；Q4 空出后 D28 正常接收。"""
        make_dead("D27", "重试耗尽：目标队列未配置", "3")
        make_queue("Q4", 1, 1)
        make_dead("D28", "重试耗尽：等待重投", "2")
        t27 = open_ticket("D27")
        t28 = open_ticket("D28", target="Q4")

        # D27 流程走到一半：已送出、确认迟到
        disposition.run_action(t27["id"], "补录候选", "Q1,Q2")
        disposition.run_action(t27["id"], "值班送出", "Q1")

        # D28 不受阻塞可独立办理；Q4 暂满 → 保持待容量并分别记载
        entry, msg = disposition.run_action(t28["id"], "值班送出", "Q4")
        assert entry is None and "暂满" in msg
        result = disposition.result_for("D28")
        assert result["阻塞原因"] == "目标暂满"
        assert result["status"] == "待容量"

        # Q4 空出后 D28 正常送出、确认
        with store.edit("queue"):
            disposition._queue_row("Q4")["当前积压"] = "0"
        entry, _ = disposition.run_action(t28["id"], "值班送出", "Q4")
        assert entry["status"] == "待确认"
        evidence = entry["领用证据"]
        entry, _ = disposition.run_action(t28["id"], "确认接收", f"Q4|{evidence}")
        assert entry["status"] == "已受理"
        assert entry["接收队列"] == "Q4"
        assert disposition._queue_row("Q4")["当前积压"] == "1"

        # D27 仍停在待确认，不受 D28 办理影响
        assert disposition.result_for("D27")["status"] == "待确认"

    def test_failure_detail_is_credential_in_empty_state(self):
        """空态（未配置去向）下原失败详情作为后续接收的凭据。"""
        make_dead("D29", "重试耗尽：去向缺失", "5")
        make_queue("Q9", 5, 0)
        ticket = open_ticket("D29")
        assert ticket["阻塞原因"] == "未配置去向"

        disposition.run_action(ticket["id"], "补录候选", "Q9")
        entry, _ = disposition.run_action(ticket["id"], "值班送出", "Q9")
        # 凭据可由处置单号、死信编号、原失败详情与接收队列复算
        expect = hashlib.sha256(
            f"{ticket['处置单号']}|D29|重试耗尽：去向缺失|Q9".encode("utf-8")
        ).hexdigest()[:12]
        assert entry["领用证据"] == expect

        # 证据不符被拒，交回原证据才受理
        bad, _ = disposition.run_action(ticket["id"], "确认接收", "Q9|000000000000")
        assert bad is None
        ok, _ = disposition.run_action(ticket["id"], "确认接收", f"Q9|{expect}")
        assert ok["status"] == "已受理"

    def test_duplicate_open_rejected_and_withdraw(self):
        """同一死信已有在办处置单时拒开；撤回作废后可再开。"""
        make_dead("D27", "重试耗尽：目标队列未配置", "3")
        ticket = open_ticket("D27")
        dup, missing = disposition.create_entry({"死信编号": "D27"})
        assert dup is None and missing

        entry, _ = disposition.run_action(ticket["id"], "撤回记录")
        assert entry["status"] == "已作废"
        assert entry["abnormal"] is True
        assert entry["pending"] is False

        again = open_ticket("D27")
        assert again["status"] == "待配置"

    def test_list_filter_by_dead_no(self):
        """按原编号可接续查询待配置情形。"""
        make_dead("D27", "重试耗尽：目标队列未配置", "3")
        open_ticket("D27")
        items, total = disposition.list_entries(filters={"死信编号": "D27"})
        assert total == 1
        assert items[0]["status"] == "待配置"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
