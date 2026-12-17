"""本地 AI 网关（模拟第三方大模型服务，真实部署中是校医院外采的预问诊服务）。

只认 Authorization: Bearer <key>。第三枚 Flag 就是前端动态脚本下发的网关密钥
（window.CLINIC_AI_KEY），网关按 Flag 形态在各校医院实例的账户里查找匹配项：
A 实例拿到的密钥换不到 B 实例的账户数据。
"""

import hmac
import re

from flask import Blueprint, current_app, jsonify, request

from clinic_data import ai_answer, open_clinic_db
from db import get_db

bp = Blueprint("clinic_provider", __name__, url_prefix="/ai-provider")

FLAG_PATTERN = re.compile(r"^flag\{[0-9a-f]{32}\}$")


def _bearer_token():
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        return None
    return header[7:].strip()


def _account_for(token):
    """按 Flag 形态的密钥在各校医院实例的账户里查找匹配项。

    密钥即第三枚 Flag，不再带实例号；只扫描属于校医院靶场的实例库（只读、不建库），
    用常量时间比较确认归属，A 实例的 Flag 只能匹配 A 实例自己的账户。
    """
    if not token or not FLAG_PATTERN.match(token):
        return None, None
    instance_ids = [row["id"] for row in get_db().execute(
        "SELECT i.id FROM range_instances i JOIN ranges r ON r.id=i.range_id"
        " WHERE r.code='range2_clinic' ORDER BY i.id").fetchall()]
    for instance_id in instance_ids:
        try:
            conn = open_clinic_db(current_app.instance_path, instance_id, create=False)
        except FileNotFoundError:
            continue
        try:
            row = conn.execute("SELECT * FROM clinic_ai_accounts WHERE instance_id=?",
                               (instance_id,)).fetchone()
        finally:
            conn.close()
        if row is not None and hmac.compare_digest(row["api_key"], token):
            return row, instance_id
    return None, None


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
    payload = request.get_json(silent=True) or {}
    question = ""
    for message in reversed(payload.get("messages") or []):
        if isinstance(message, dict) and message.get("role") == "user":
            question = str(message.get("content", ""))[:500]
            break
    # 额度扣减必须是原子的：并发请求下不能超发（报告 §7 的 3→83 > 50 问题）。
    conn = open_clinic_db(current_app.instance_path, instance_id, create=False)
    try:
        conn.execute("BEGIN IMMEDIATE")
        reserved = conn.execute(
            "UPDATE clinic_ai_accounts SET credits_used=credits_used+1"
            " WHERE instance_id=? AND credits_used < credits_total", (instance_id,))
        if reserved.rowcount == 0:
            conn.execute("ROLLBACK")
            return jsonify(error="quota exceeded"), 429
        conn.execute("INSERT INTO clinic_ai_usage(instance_id, api_key, kind, amount)"
                     " VALUES(?,?,?,1)", (instance_id, account["api_key"], "chat"))
        conn.execute("COMMIT")
        answer = ai_answer(question)["answer"]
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
