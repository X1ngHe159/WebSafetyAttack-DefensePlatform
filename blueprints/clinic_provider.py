"""本地 AI 网关（模拟第三方大模型服务，真实部署中是校医院外采的预问诊服务）。

只认 Authorization: Bearer <key>。密钥带实例号前缀，网关据此只打开对应实例的
校医院数据库：A 实例拿到的密钥换不到 B 实例的账户数据。
"""

import re

from flask import Blueprint, current_app, jsonify, request

from clinic_data import ai_answer, open_clinic_db
from db import get_db

bp = Blueprint("clinic_provider", __name__, url_prefix="/ai-provider")

KEY_PATTERN = re.compile(r"^clinic_sk_(\d+)_([0-9a-f]{32})$")


def _bearer_token():
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        return None
    return header[7:].strip()


def _account_for(token):
    """按密钥里的实例号打开对应实例库，只认本实例的账户。"""
    match = KEY_PATTERN.match(token or "")
    if not match:
        return None, None
    instance_id = int(match.group(1))
    if get_db().execute("SELECT 1 FROM range_instances WHERE id=?",
                        (instance_id,)).fetchone() is None:
        return None, None
    conn = open_clinic_db(current_app.instance_path, instance_id)
    try:
        row = conn.execute("SELECT * FROM clinic_ai_accounts WHERE instance_id=?",
                           (instance_id,)).fetchone()
    finally:
        conn.close()
    if row is None or row["api_key"] != token:
        return None, None
    return row, instance_id


def _require_account():
    token = _bearer_token()
    if not token:
        return None, None, (jsonify(error="missing api key"), 401)
    account, instance_id = _account_for(token)
    if account is None:
        return None, None, (jsonify(error="invalid api key"), 401)
    return account, instance_id, None


@bp.post("/v1/chat/completions")
def chat_completions():
    account, instance_id, error = _require_account()
    if error is not None:
        return error
    if account["credits_used"] >= account["credits_total"]:
        return jsonify(error="quota exceeded"), 429
    payload = request.get_json(silent=True) or {}
    question = ""
    for message in reversed(payload.get("messages") or []):
        if isinstance(message, dict) and message.get("role") == "user":
            question = str(message.get("content", ""))[:500]
            break
    answer = ai_answer(question)["answer"]
    conn = open_clinic_db(current_app.instance_path, instance_id)
    try:
        conn.execute("UPDATE clinic_ai_accounts SET credits_used=credits_used+1"
                     " WHERE instance_id=?", (instance_id,))
        conn.execute("INSERT INTO clinic_ai_usage(instance_id, api_key, kind, amount)"
                     " VALUES(?,?,?,1)", (instance_id, account["api_key"], "chat"))
        used = conn.execute("SELECT credits_used FROM clinic_ai_accounts WHERE instance_id=?",
                            (instance_id,)).fetchone()["credits_used"]
    finally:
        conn.close()
    return jsonify({
        "id": "chatcmpl-clinic",
        "object": "chat.completion",
        "model": payload.get("model") or "clinic-triage-1",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": answer},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": len(question), "completion_tokens": len(answer),
                  "total_tokens": len(question) + len(answer),
                  "credits_used": used},
    })


@bp.get("/v1/account")
def account_info():
    account, _instance_id, error = _require_account()
    if error is not None:
        return error
    return jsonify({
        "account_id": "clinic-ai-%s" % account["instance_id"],
        "instance_id": account["instance_id"],
        "plan": "校园预问诊 · 基础版",
        "credits_total": account["credits_total"],
        "credits_used": account["credits_used"],
        "audit_note": account["audit_note"],
    })
