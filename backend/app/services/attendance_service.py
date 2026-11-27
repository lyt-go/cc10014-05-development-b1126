"""考勤服务命名兼容模块。"""
from app.services.team_checkin import (  # noqa: F401
    AttendanceService,
    BatchCheckInResult,
    claim_start,
    find_receipt,
    list_receipts,
    submit_batch_checkin,
    transfer_assignment,
)
