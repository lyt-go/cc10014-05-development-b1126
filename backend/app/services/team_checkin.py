"""班组签到服务的命名兼容入口。

主实现位于 ``craftsman_assign.CraftsmanAssignService`` 和 ``attendance`` 领域模块；
部分测试/调用方可能按业务对象名查找本模块。
"""
from __future__ import annotations

from app.services.attendance import (
    BatchCheckInResult,
    claim_start,
    find_receipt,
    list_receipts,
    submit_batch_checkin,
    transfer_assignment,
)
from app.services.craftsman_assign import CraftsmanAssignService


class TeamCheckInService(CraftsmanAssignService):
    """批量签到/回执服务，继承工匠分配领域的全部能力。"""

    MODULE = "team_checkin"
    ENTITY = "班组签到回执"


class TeamCheckinService(TeamCheckInService):
    pass


class AttendanceService(CraftsmanAssignService):
    MODULE = "team_checkin"
    ENTITY = "考勤签到回执"


__all__ = [
    "BatchCheckInResult",
    "TeamCheckInService",
    "TeamCheckinService",
    "AttendanceService",
    "submit_batch_checkin",
    "transfer_assignment",
    "claim_start",
    "find_receipt",
    "list_receipts",
]
