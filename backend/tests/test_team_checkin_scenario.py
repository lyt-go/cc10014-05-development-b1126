"""批量班组签到、回执放行与并发调班场景测试。"""
from __future__ import annotations

import threading

import pytest

from app.services.craftsman_assign import CraftsmanAssignService
from app.services.work_sequence import WorkSequenceService
from app.store import store


craftsman = CraftsmanAssignService()
work = WorkSequenceService()


@pytest.fixture(autouse=True)
def reset_scenario_store():
    store._idempotent_log.clear()
    store._resource_locks.clear()
    for table in ("team_checkin", "idempotent_request"):
        store._tables[table] = []
    for name in list(store._tables):
        if name not in {"team_checkin", "idempotent_request"}:
            # 测试中直接重建所需数据，避免依赖通用 seed。
            store._tables[name] = []
    yield


def create_work(name: str, area: str):
    row, missing = work.create_entry({
        "工序名称": name,
        "前置工序": "无",
        "所需工匠": "挂瓦工、起运工",
        "施工区域": area,
    })
    assert missing == []
    return row


def create_assignment(name: str, role: str, process: str, area: str, *, shift: str = "白班", date: str = "2026-11-27", team: str = "挂瓦组"):
    row, missing = craftsman.create_entry({
        "工匠姓名": name,
        "技艺类别": role,
        "资质等级": "高级",
        "分配工序": process,
        "施工区域": area,
        "班次": shift,
        "到岗日期": date,
        "班组编号": team,
    })
    assert missing == []
    updated, msg = craftsman.run_action(row["id"], "执行分配")
    assert updated is not None, msg
    return store.find("craftsman_assign", row["id"])


def test_batch_checkin_requires_both_roles_and_identifies_assignment():
    north = create_work("北屋面瓦作", "北屋面")
    jia = create_assignment("甲", "挂瓦工", "北屋面瓦作", "北屋面")
    qi = create_assignment("齐运", "起运工", "北屋面瓦作", "北屋面")

    result = craftsman.batch_checkin({
        "idempotency_key": "north-batch-1",
        "team": "挂瓦组",
        "date": "2026-11-27",
        "shift": "白班",
        "assignment_ids": [jia["id"], qi["id"]],
    })

    assert result["ok"] is True, result["message"]
    receipt = result["receipt"]
    assert receipt["can_start"] is True
    assert store.find("craftsman_assign", jia["id"])["status"] == "已到岗"

    started, msg = work.run_action(north["id"], "开始施工", {"receipt_id": receipt["id"]})
    assert started is not None, msg
    assert started["status"] == "施工中"
    assert store.find("team_checkin", receipt["id"])["status"] == "已使用"


def test_one_receipt_cannot_release_south_and_duplicate_checkin_is_idempotent():
    north = create_work("北屋面瓦作", "北屋面")
    south = create_work("南屋面瓦作", "南屋面")
    jia = create_assignment("甲", "挂瓦工", "北屋面瓦作", "北屋面")
    qi = create_assignment("齐运", "起运工", "北屋面瓦作", "北屋面")

    first = craftsman.batch_checkin({
        "idempotency_key": "same-batch",
        "assignment_ids": [jia["id"], qi["id"]],
    })
    assert first["ok"] is True, first["message"]
    receipt_id = first["receipt_id"]

    north_start, msg = work.run_action(north["id"], "开始施工", {"receipt_id": receipt_id})
    assert north_start is not None, msg

    south_start, south_msg = work.run_action(south["id"], "开始施工", {"receipt_id": receipt_id})
    assert south_start is None
    assert "不能" in south_msg or "已用于" in south_msg

    south_jia = create_assignment("南甲", "挂瓦工", "南屋面瓦作", "南屋面")
    south_yun = create_assignment("南运", "起运工", "南屋面瓦作", "南屋面")
    south_checkin = craftsman.batch_checkin({
        "idempotency_key": "south-batch",
        "assignment_ids": [south_jia["id"], south_yun["id"]],
    })
    assert south_checkin["ok"] is True, south_checkin["message"]
    south_own_start, south_own_msg = work.run_action(
        south["id"], "开始施工", {"receipt_id": south_checkin["receipt_id"]}
    )
    assert south_own_start is not None, south_own_msg
    assert south_own_start["status"] == "施工中"

    before = len(store.rows("team_checkin"))
    duplicate = craftsman.batch_checkin({
        "idempotency_key": "same-batch",
        "assignment_ids": [jia["id"], qi["id"]],
    })
    assert duplicate["duplicate"] is True
    assert duplicate["receipt_id"] == receipt_id
    assert len(store.rows("team_checkin")) == before == 2


def test_transfer_first_makes_old_checkin_fail_and_duplicate_does_not_restore_old_shift():
    north = create_work("北屋面瓦作", "北屋面")
    create_work("南屋面瓦作", "南屋面")
    jia = create_assignment("甲", "挂瓦工", "北屋面瓦作", "北屋面")
    qi = create_assignment("齐运", "起运工", "北屋面瓦作", "北屋面")

    transferred, msg = craftsman.transfer_assignment(jia["id"], {
        "target_process": "南屋面瓦作",
        "target_area": "南屋面",
    })
    assert transferred is not None, msg
    assert store.find("craftsman_assign", jia["id"])["分配工序"] == "南屋面瓦作"

    result = craftsman.batch_checkin({
        "idempotency_key": "late-north-checkin",
        "process": "北屋面瓦作",
        "area": "北屋面",
        "date": "2026-11-27",
        "shift": "白班",
        "assignment_ids": [jia["id"], qi["id"]],
    })
    entry, message = tuple(result)
    assert entry is None
    assert result["ok"] is False
    assert str(jia["id"]) in message
    assert "南屋面" in message
    assert any(item["assignment_id"] == jia["id"] and item["ok"] is False for item in result["items"])
    failed_receipt = result["receipt"]
    assert failed_receipt["can_start"] is False
    assert "挂瓦工" in failed_receipt["missing_roles"]

    # 重复提交同一份迟到签到，只能返回原失败结果，不能把甲写回北屋面。
    replay = craftsman.batch_checkin({
        "idempotency_key": "late-north-checkin",
        "assignment_ids": [jia["id"], qi["id"]],
    })
    assert replay["duplicate"] is True
    assert store.find("craftsman_assign", jia["id"])["分配工序"] == "南屋面瓦作"

    yi = create_assignment("乙", "挂瓦工", "北屋面瓦作", "北屋面")
    replacement = craftsman.batch_checkin({
        "idempotency_key": "north-with-yi",
        "assignment_ids": [yi["id"], qi["id"]],
    })
    assert replacement["ok"] is True, replacement["message"]
    started, start_msg = work.run_action(north["id"], "开始施工", {"receipt_id": replacement["receipt_id"]})
    assert started is not None, start_msg


def test_used_north_receipt_wins_over_late_transfer():
    north = create_work("北屋面瓦作", "北屋面")
    jia = create_assignment("甲", "挂瓦工", "北屋面瓦作", "北屋面")
    qi = create_assignment("齐运", "起运工", "北屋面瓦作", "北屋面")

    checkin = craftsman.batch_checkin({"assignment_ids": [jia["id"], qi["id"]]})
    assert checkin["ok"] is True
    started, msg = work.run_action(north["id"], "开始施工", {"receipt_id": checkin["receipt_id"]})
    assert started is not None, msg

    transferred, transfer_msg = craftsman.transfer_assignment(jia["id"], {"target_process": "南屋面瓦作"})
    assert transferred is None
    assert "回执" in transfer_msg
    assert store.find("craftsman_assign", jia["id"])["分配工序"] == "北屋面瓦作"
    assert store.find("work_sequence", north["id"])["status"] == "施工中"


def test_same_name_is_distinguished_by_original_assignment_scope():
    north_john = create_assignment("张三", "挂瓦工", "北屋面瓦作", "北屋面")
    south_john = create_assignment("张三", "挂瓦工", "南屋面瓦作", "南屋面")
    north_transport = create_assignment("齐运", "起运工", "北屋面瓦作", "北屋面")

    ambiguous = craftsman.batch_checkin({
        "team": "挂瓦组",
        "date": "2026-11-27",
        "shift": "白班",
        "names": ["张三"],
    })
    assert ambiguous["ok"] is False
    assert "同名" in ambiguous["message"]

    scoped = craftsman.batch_checkin({
        "team": "挂瓦组",
        "process": "北屋面瓦作",
        "date": "2026-11-27",
        "shift": "白班",
        "names": ["张三", "齐运"],
    })
    assert scoped["ok"] is True, scoped["message"]
    effective_ids = {item["assignment_id"] for item in scoped["effective_items"]}
    assert north_john["id"] in effective_ids
    assert south_john["id"] not in effective_ids
    assert north_transport["id"] in effective_ids


def test_concurrent_checkin_and_transfer_never_restore_old_assignment():
    north = create_work("北屋面瓦作", "北屋面")
    jia = create_assignment("甲", "挂瓦工", "北屋面瓦作", "北屋面")
    qi = create_assignment("齐运", "起运工", "北屋面瓦作", "北屋面")

    errors: list[Exception] = []
    barrier = threading.Barrier(2)

    def checkin_worker():
        try:
            barrier.wait()
            craftsman.batch_checkin({
                "idempotency_key": "concurrent-batch",
                "process": "北屋面瓦作",
                "area": "北屋面",
                "date": "2026-11-27",
                "shift": "白班",
                "assignment_ids": [jia["id"], qi["id"]],
            })
        except Exception as exc:  # pragma: no cover - 并发诊断
            errors.append(exc)

    def transfer_worker():
        try:
            barrier.wait()
            craftsman.transfer_assignment(jia["id"], {
                "idempotency_key": "concurrent-transfer",
                "target_process": "南屋面瓦作",
            })
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=checkin_worker), threading.Thread(target=transfer_worker)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert not errors
    final_jia = store.find("craftsman_assign", jia["id"])
    receipts = store.rows("team_checkin")
    assert receipts

    successful = [r for r in receipts if r.get("can_start") and r.get("status") == "已受理"]
    if final_jia["分配工序"] == "北屋面瓦作":
        # 只有签到先受理且调班因开工/回执使用被拒，或测试另外领取开工后，才允许留在北屋面。
        assert successful
    else:
        assert final_jia["分配工序"] == "南屋面瓦作"
        # 调班在后时，未使用的北屋面成功回执必须已失效；不能仍可放行。
        assert all(r.get("status") != "已受理" for r in successful)

    # 无论竞态结果如何，重复并发签到都不能把甲重新派回北屋面。
    replay = craftsman.batch_checkin({
        "idempotency_key": "concurrent-batch",
        "assignment_ids": [jia["id"], qi["id"]],
    })
    assert replay["duplicate"] is True
    if final_jia["分配工序"] == "南屋面瓦作":
        assert store.find("craftsman_assign", jia["id"])["分配工序"] == "南屋面瓦作"
