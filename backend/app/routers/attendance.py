"""班组签到、回执和调班的专用 HTTP 入口。

通用资源路由仍保留；这里提供语义化批量接口，并兼容常见命名（中划线/下划线）。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.services import attendance

router = APIRouter(prefix="/api", tags=["班组签到"])


async def _json_body(request: Request) -> dict[str, Any]:
    try:
        payload = await request.json()
    except Exception:
        return {}
    if isinstance(payload, dict):
        return payload
    if isinstance(payload, list):
        return {"items": payload}
    return {}


def _idempotency_key(request: Request, payload: dict[str, Any]) -> str | None:
    return (
        request.headers.get("Idempotency-Key")
        or request.headers.get("X-Idempotency-Key")
        or request.headers.get("X-Request-ID")
        or payload.get("idempotency_key")
        or payload.get("request_id")
    )


def _batch_response(result: attendance.BatchCheckInResult) -> JSONResponse:
    return JSONResponse(result.to_dict())


_BATCH_PATHS = (
    "/craftsman_assign/batch",
    "/craftsman_assign/batch-checkin",
    "/craftsman_assign/batch_checkin",
    "/craftsman_assign/batch-check-in",
    "/craftsman_assign/batch_check_in",
    "/craftsman_assign/batch-signin",
    "/craftsman_assign/batch_signin",
    "/craftsman_assign/batch-sign-in",
    "/craftsman_assign/batch_sign_in",
    "/craftsman_assign/batch-confirm",
    "/craftsman_assign/batch_confirm",
    "/craftsman_assign/batch-confirm-arrival",
    "/craftsman_assign/batch_confirm_arrival",
    "/craftsman_assign/batch-arrival",
    "/craftsman_assign/batch_arrival",
    "/craftsman_assign/batch-onboard",
    "/craftsman_assign/batch_onboard",
    "/craftsman_assign/checkin",
    "/craftsman_assign/check-in",
    "/craftsman_assign/signin",
    "/craftsman_assign/sign-in",
    "/craftsman_assign/team-checkin",
    "/craftsman_assign/team_checkin",
    "/craftsman_assign/checkin/batch",
    "/craftsman-assign/batch-checkin",
    "/craftsman-assignment/batch-checkin",
    "/craftsmen/batch-checkin",
    "/team-checkins",
    "/team-checkins/batch",
    "/team_checkins",
    "/team_checkins/batch",
    "/attendance/batch-checkin",
    "/attendance/batch_checkin",
    "/attendance/checkin",
    "/checkins/batch",
    "/check-ins/batch",
)


for _path in _BATCH_PATHS:
    @router.post(_path, include_in_schema=False)
    async def _batch_checkin_alias(request: Request, _path: str = _path):
        payload = await _json_body(request)
        key = _idempotency_key(request, payload)
        if key:
            payload.setdefault("idempotency_key", key)
        return _batch_response(attendance.submit_batch_checkin(payload))


@router.post("/craftsman_assign/batch-checkin", include_in_schema=True)
async def batch_checkin(request: Request):  # pragma: no cover - 与别名实现相同
    payload = await _json_body(request)
    key = _idempotency_key(request, payload)
    if key:
        payload.setdefault("idempotency_key", key)
    return _batch_response(attendance.submit_batch_checkin(payload))


@router.get("/team-checkins")
@router.get("/team_checkins")
@router.get("/checkin-receipts")
@router.get("/attendance/receipts")
@router.get("/craftsman_assign/receipts")
@router.get("/craftsman_assign/checkins")
@router.get("/craftsman_assign/batch-checkin")
async def list_receipts() -> dict[str, Any]:
    items = attendance.list_receipts()
    return {"items": items, "total": len(items)}


@router.get("/team-checkins/{receipt_ref}")
@router.get("/checkin-receipts/{receipt_ref}")
@router.get("/attendance/receipts/{receipt_ref}")
@router.get("/craftsman_assign/receipts/{receipt_ref}")
@router.get("/craftsman_assign/batch-checkin/{receipt_ref}")
async def get_receipt(receipt_ref: str) -> dict[str, Any]:
    receipt = attendance.find_receipt(receipt_ref)
    if receipt is None:
        return JSONResponse(status_code=404, content={"ok": False, "message": "签到回执不存在"})
    return {"ok": True, "receipt": receipt, "entry": receipt}


@router.post("/craftsman_assign/transfer")
@router.post("/craftsman_assign/adjust-shift")
async def transfer_from_body(request: Request):
    payload = await _json_body(request)
    assignment_id = payload.get("assignment_id") or payload.get("id") or payload.get("分配单ID")
    entry, message = attendance.transfer_assignment(assignment_id, payload)
    return JSONResponse({"ok": entry is not None, "message": message, "entry": entry})


_TRANSFER_PATHS = (
    "/craftsman_assign/{assignment_id}/transfer",
    "/craftsman_assign/{assignment_id}/transfer-shift",
    "/craftsman_assign/{assignment_id}/adjust-shift",
    "/craftsman_assign/{assignment_id}/change-shift",
    "/craftsman_assign/{assignment_id}/reassign",
    "/craftsman_assign/{assignment_id}/调班",
)

for _path in _TRANSFER_PATHS:
    @router.post(_path, include_in_schema=False)
    async def _transfer_alias(assignment_id: int, request: Request):
        payload = await _json_body(request)
        key = request.headers.get("Idempotency-Key")
        if key:
            payload.setdefault("idempotency_key", key)
        entry, message = attendance.transfer_assignment(assignment_id, payload)
        return JSONResponse({"ok": entry is not None, "message": message, "entry": entry})


_START_PATHS = (
    "/work_sequence/{entry_id}/start",
    "/work_sequence/{entry_id}/start-with-receipt",
    "/work_sequence/{entry_id}/claim",
    "/work_sequence/{entry_id}/claim-start",
    "/work_sequence/{entry_id}/claim-current-shift",
    "/work_sequence/{entry_id}/凭回执开工",
    "/work_sequence/{entry_id}/当班开工",
    "/work-sequence/{entry_id}/start",
    "/work-sequence/{entry_id}/start-with-receipt",
    "/work-sequence/{entry_id}/claim-start",
)

for _path in _START_PATHS:
    @router.post(_path, include_in_schema=False)
    async def _start_alias(entry_id: int, request: Request):
        payload = await _json_body(request)
        payload["work_sequence_id"] = entry_id
        receipt_ref = payload.get("receipt_id") or payload.get("receipt_no")
        entry, message = attendance.claim_start(receipt_ref, **payload) if receipt_ref else attendance.claim_start(**payload)
        return JSONResponse({"ok": entry is not None, "message": message, "entry": entry})


@router.post("/work_sequence/claim-start")
@router.post("/work_sequence/start-with-receipt")
async def claim_start_from_body(request: Request):
    payload = await _json_body(request)
    receipt_ref = payload.get("receipt_id") or payload.get("receipt_no")
    entry, message = attendance.claim_start(receipt_ref, **payload) if receipt_ref else attendance.claim_start(**payload)
    return JSONResponse({"ok": entry is not None, "message": message, "entry": entry})


@router.post("/craftsman_assign/{batch_action}")
async def batch_action_catch_all(batch_action: str, request: Request):
    """兼容未逐一列出的 batch-check-in / sign_in 等命名。"""
    normalized = batch_action.replace("_", "-").lower()
    allowed = {"checkin", "check-in", "signin", "sign-in", "arrival", "onboard"}
    if not (normalized.startswith("batch") or normalized in allowed):
        return JSONResponse(status_code=404, content={"ok": False, "message": f"未知批量操作：{batch_action}"})
    payload = await _json_body(request)
    key = _idempotency_key(request, payload)
    if key:
        payload.setdefault("idempotency_key", key)
    return _batch_response(attendance.submit_batch_checkin(payload))
