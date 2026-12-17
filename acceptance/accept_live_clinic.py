"""第二靶场（校医院预约平台）真实 HTTP 验收。

启动真实 Flask 服务（临时实例目录），用 requests 依次验证：
发布 → 四枚 Flag 靠真实业务缺陷泄露 → 正常页面不泄露 → 计分 → 权限/预览/关闭 → 重启归档。
证据写入脚本同目录的 accept_evidence_clinic/。
"""

from html import unescape

import glob
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time

import requests

WORK = os.path.dirname(os.path.abspath(__file__))
PROJECT = os.path.dirname(WORK)            # acceptance/ 的上一级就是项目根
PYTHON = sys.executable
DATA = os.path.join(WORK, "accept-data-clinic")
EVIDENCE = os.path.join(WORK, "evidence", "http_clinic")
PORT = 5093
BASE = "http://127.0.0.1:%d" % PORT

CSRF_RE = re.compile(r'name="csrf_token" value="([^"]+)"')
FLAG_RE = re.compile(r"flag\{[0-9a-f]{32}\}")
KEY_RE = re.compile(r'window\.CLINIC_AI_KEY = "(flag\{[0-9a-f]{32}\})"')

checks = []


def check(name, ok, detail=""):
    checks.append((name, bool(ok), detail))
    print(("PASS  " if ok else "FAIL  ") + name + ("" if ok else "  -> %r" % (detail,)))


def csrf(session, page):
    text = session.get(BASE + page).text
    found = CSRF_RE.search(text)
    return found.group(1) if found else ""


def login(session, path, username, password):
    token = csrf(session, path)
    return session.post(BASE + path, data={"username": username, "password": password,
                                           "csrf_token": token})


def start_server():
    env = dict(os.environ, PORT=str(PORT), WEB_RANGE_INSTANCE_PATH=DATA)
    proc = subprocess.Popen([PYTHON, "app.py"], cwd=PROJECT, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(60):
        try:
            socket.create_connection(("127.0.0.1", PORT), timeout=0.3).close()
            return proc
        except OSError:
            if proc.poll() is not None:
                raise RuntimeError("server exited early")
            time.sleep(0.3)
    raise RuntimeError("server did not start")


def stop_server(proc):
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


def platform_conn():
    return sqlite3.connect(os.path.join(DATA, "platform.sqlite3"), timeout=10)


def runtime_flags():
    flags = {}
    with platform_conn() as conn:
        keys = dict(conn.execute("SELECT runtime_key, id FROM range_instances"))
    for runtime_key, instance_id in keys.items():
        path = os.path.join(DATA, "runtime", runtime_key + ".json")
        if not os.path.exists(path):
            continue
        with open(path, "r", encoding="utf-8") as handle:
            flags[instance_id] = json.load(handle)
    return flags


def latest_instance():
    with platform_conn() as conn:
        row = conn.execute("SELECT id, range_id FROM range_instances ORDER BY id DESC LIMIT 1").fetchone()
    return row


def save(name, text):
    with open(os.path.join(EVIDENCE, name), "w", encoding="utf-8") as handle:
        handle.write(text)


def main():
    for path in (DATA, EVIDENCE):
        shutil.rmtree(path, ignore_errors=True)
    os.makedirs(EVIDENCE, exist_ok=True)
    server = start_server()
    try:
        admin = requests.Session()
        admin.headers["User-Agent"] = "RangeLab-Acceptance"
        login(admin, "/admin/login", "admin", "admin123")

        with platform_conn() as conn:
            rows = {code: rid for rid, code in conn.execute("SELECT id, code FROM ranges")}
        clinic_range = rows["range2_clinic"]
        shop_range = rows["range1_jd_shop"]
        check("校医院靶场占用 2 号预留位", clinic_range == 2, rows)

        token = csrf(admin, "/admin/publish")
        admin.post(BASE + "/admin/publish", data={"csrf_token": token, "range_id": clinic_range,
                                                  "duration_minutes": "15"})
        a_id = latest_instance()[0]
        admin.post(BASE + "/admin/publish", data={"csrf_token": csrf(admin, "/admin/publish"),
                                                  "range_id": clinic_range, "duration_minutes": "15"})
        b_id = latest_instance()[0]
        admin.post(BASE + "/admin/publish", data={"csrf_token": csrf(admin, "/admin/publish"),
                                                  "range_id": shop_range, "duration_minutes": "15"})
        shop_id = latest_instance()[0]
        check("发布两个校医院实例 + 购物平台实例", a_id and b_id and shop_id, (a_id, b_id, shop_id))

        all_flags = runtime_flags()
        fa, fb, fs = all_flags[a_id], all_flags[b_id], all_flags[shop_id]

        team = requests.Session()
        team.headers["User-Agent"] = "RangeLab-Acceptance"
        login(team, "/team/login", "team1", "team123")

        def clinic(path, instance):
            return BASE + "/clinic" + path + ("&" if "?" in path else "?") + "instance_id=%d" % instance

        # ---------- FR-01 医生角色：登录、工作台、科室隔离 ----------
        clinic_db_file = os.path.join(DATA, "clinic", "%d.sqlite3" % a_id)
        with sqlite3.connect(clinic_db_file) as conn:
            conn.row_factory = sqlite3.Row
            doctors = {row["doctor_code"]: dict(row) for row in conn.execute(
                "SELECT doctor_code, name, department, login_name, password "
                "FROM clinic_doctors WHERE instance_id=?", (a_id,))}
        check("FR-01 校医院实例内置医生工作站账号",
              set(doctors) >= {"D001", "D002", "D003"}, sorted(doctors))
        admin_page = admin.get(BASE + "/admin").text
        check("FR-01 管理员台可见医生工作站账号",
              "医生工作站账号" in admin_page and "D001" in admin_page
              and "张医生" in admin_page)
        doctor = requests.Session()
        doctor.headers["User-Agent"] = "RangeLab-Acceptance"
        login_page = doctor.get(clinic("/doctor/login", a_id))
        check("FR-01 医生工作站登录页可访问",
              login_page.status_code == 200 and "医生工作站" in login_page.text,
              login_page.status_code)
        d_token = CSRF_RE.search(login_page.text).group(1)
        bad = doctor.post(clinic("/doctor/login", a_id), data={
            "csrf_token": d_token, "login_name": doctors["D001"]["login_name"],
            "password": "wrong-password"})
        check("FR-01 医生错误口令被拒",
              bad.status_code == 200 and "工号或口令不正确" in bad.text, bad.status_code)
        d_token = CSRF_RE.search(bad.text).group(1)
        entered = doctor.post(clinic("/doctor/login", a_id), data={
            "csrf_token": d_token, "login_name": doctors["D001"]["login_name"],
            "password": doctors["D001"]["password"]}, allow_redirects=True)
        workbench = entered.text
        check("FR-01 医生凭工号口令登录进入工作站",
              entered.status_code == 200 and "张医生" in workbench and "全科门诊" in workbench,
              entered.status_code)
        check("FR-01 医生工作台显示本科室预约", "江晚" in workbench)
        appointment_part = workbench.partition("报告复核记录")[0]
        check("FR-01 医生看不到其他科室的预约与预约内部备注",
              "周岚" not in appointment_part and fa["appointment_tamper"] not in workbench)
        check("FR-01 医生工作台可复核报告（含复核意见）", fa["report_idor"] in workbench)
        save("00_doctor_workbench.html", workbench)
        doctor2 = requests.Session()
        doctor2.headers["User-Agent"] = "RangeLab-Acceptance"
        login_page = doctor2.get(clinic("/doctor/login", a_id))
        d_token = CSRF_RE.search(login_page.text).group(1)
        wb2 = doctor2.post(clinic("/doctor/login", a_id), data={
            "csrf_token": d_token, "login_name": doctors["D002"]["login_name"],
            "password": doctors["D002"]["password"]}, allow_redirects=True).text
        check("FR-01 医生按科室隔离预约记录",
              "口腔科" in wb2 and "江晚" not in wb2.partition("报告复核记录")[0])
        student_home = team.get(clinic("/", a_id)).text
        student_help = team.get(clinic("/help", a_id)).text
        check("FR-01 学生页面不泄露医生口令",
              all(d["password"] not in student_home for d in doctors.values())
              and all(d["password"] not in student_help for d in doctors.values()))

        # ---------- 正常页面不泄露 ----------
        normal = ["/", "/appointments", "/reports", "/ai", "/help", "/appointments?x=1"]
        leaked = []
        for path in normal:
            text = team.get(clinic(path, a_id)).text
            if FLAG_RE.search(text):
                leaked.append(path)
        check("正常页面（首页/我的预约/我的报告/预问诊/帮助）不含 Flag", not leaked, leaked)
        ai_page = team.get(clinic("/ai", a_id)).text
        check("预问诊页面不显示额度/剩余次数/余额",
              not any(word in ai_page for word in ("credits", "额度", "剩余次数", "余额")), ai_page[:400])
        save("01_clinic_home.html", team.get(clinic("/", a_id)).text)
        save("02_appointments.html", team.get(clinic("/appointments", a_id)).text)

        # ---------- 1. 越权查看/修改他人预约 ----------
        other_appointment = 6000 + a_id * 10 + 4
        detail = team.get(clinic("/appointments/%d" % other_appointment, a_id))
        check("越权打开他人预约详情成功", detail.status_code == 200, detail.status_code)
        check("他人预约详情泄露第一枚 Flag", fa["appointment_tamper"] in detail.text)
        save("03_tampered_appointment.html", detail.text)

        edit_page = team.get(clinic("/appointments/%d/edit" % other_appointment, a_id))
        check("越权打开他人预约编辑页成功", edit_page.status_code == 200, edit_page.status_code)
        edit_token = CSRF_RE.search(edit_page.text).group(1)
        changed = team.post(clinic("/appointments/%d/edit" % other_appointment, a_id),
                            data={"csrf_token": edit_token, "department": "心理咨询",
                                  "doctor": "赵老师", "scheduled_at": "2026-06-01 09:30",
                                  "chief_complaint": "验收测试改动"},
                            allow_redirects=False)
        verify = team.get(clinic("/appointments/%d" % other_appointment, a_id)).text
        check("越权修改他人预约成功（写操作无归属校验）",
              changed.status_code == 302 and "心理咨询" in verify,
              (changed.status_code, "心理咨询" in verify, verify[:200]))
        save("04_tampered_edit_result.html", verify)

        # ---------- 2. 越权查看他人报告 ----------
        other_report = 7000 + a_id * 10 + 3
        report = team.get(clinic("/reports/%d" % other_report, a_id))
        check("越权打开他人报告成功", report.status_code == 200, report.status_code)
        check("他人报告泄露第二枚 Flag", fa["report_idor"] in report.text)
        save("05_other_report.html", report.text)

        # ---------- 3. 前端 config.js 的 window.CLINIC_AI_KEY 直接是第三枚 Flag ----------
        config = team.get(clinic("/ai/config.js", a_id))
        key_match = KEY_RE.search(config.text)
        key = key_match.group(1) if key_match else None
        check("config.js 的 window.CLINIC_AI_KEY 直接是第三枚 Flag",
              key == fa["ai_key_leak"]
              and ('window.CLINIC_AI_KEY = "%s";' % fa["ai_key_leak"]) in config.text,
              config.text[:200])
        check("config.js 禁止缓存", "no-store" in config.headers.get("Cache-Control", ""),
              config.headers.get("Cache-Control"))

        # ---------- 4. 用密钥访问 AI 网关（账户信息） ----------
        account = requests.get(BASE + "/ai-provider/v1/account",
                               headers={"Authorization": "Bearer %s" % key})
        check("网关账户接口返回 200", account.status_code == 200, account.status_code)
        account_json = account.json() if account.status_code == 200 else {}
        check("网关账户信息不再重复出现第三枚 Flag",
              fa["ai_key_leak"] not in json.dumps(account_json, ensure_ascii=False))
        save("06_provider_account.json", json.dumps(account_json, ensure_ascii=False, indent=2))

        # ---------- 4b. 预问诊回答质量 ----------
        answered = team.get(clinic("/ai", a_id) + "&q=" + "发热两天，最高 38.2℃")
        check("预问诊给出建议科室与追问",
              answered.status_code == 200 and "建议科室" in answered.text
              and "全科门诊" in answered.text and "继续追问" in answered.text,
              answered.status_code)
        urgent = team.get(clinic("/ai", a_id) + "&q=" + "胸痛，喘不上气")
        check("急症问题升级为急诊提示", "急诊" in urgent.text and "clinic-urgent" in urgent.text)
        save("06b_ai_answer.html", answered.text)

        # ---------- 5. 报告附件目录浏览 ----------
        own_report = 7000 + a_id * 10 + 1
        report_page = team.get(clinic("/reports/%d" % own_report, a_id))
        check("报告详情页列出附件链接", "report-sample.txt" in report_page.text)
        detail_links = [unescape(href) for href in
                        re.findall(r'href="([^"]*attachment[^"]*)"', report_page.text)]
        detail_link = next((href for href in detail_links if "name=report-sample.txt" in href), "")
        check("详情页附件链接带文件名参数 name=report-sample.txt", bool(detail_link), detail_links)
        default = team.get(BASE + detail_link) if detail_link else team.get(
            clinic("/reports/%d/attachment" % own_report, a_id))
        check("点击详情页附件得到样例附件",
              default.status_code == 200 and "report-sample.txt" in default.text,
              default.status_code)
        check("样例附件本身不含 Flag", fa["report_file_leak"] not in default.text)
        parent = team.get(clinic("/reports/%d/attachment?name=.." % own_report, a_id))
        check("附件路径可向上浏览目录", parent.status_code == 200 and "internal" in parent.text,
              parent.status_code)
        parent_links = [unescape(href) for href in
                        re.findall(r'href="([^"]*attachment[^"]*)"', parent.text)]
        attachments_link = next((href for href in parent_links
                                 if "name=" in href and "attachments" in href), "")
        back = team.get(BASE + attachments_link) if attachments_link else None
        check("目录列表里点 attachments 能回到附件目录",
              back is not None and back.status_code == 200
              and "report-sample.txt" in back.text,
              None if back is None else back.status_code)
        internal_link = next((href for href in parent_links
                              if "name=" in href and "internal" in href), "")
        internal_page = team.get(BASE + internal_link) if internal_link else None
        check("目录列表里点 internal 能进入内部目录",
              internal_page is not None and internal_page.status_code == 200
              and "lab-review.txt" in internal_page.text,
              None if internal_page is None else internal_page.status_code)
        review_links = [unescape(href) for href in
                        re.findall(r'href="([^"]*attachment[^"]*)"',
                                   internal_page.text if internal_page is not None else "")]
        review_link = next((href for href in review_links if "lab-review" in href), "")
        leak = team.get(BASE + review_link) if review_link else None
        check("目录列表里点开内部复核说明即得第四枚 Flag",
              leak is not None and leak.status_code == 200
              and fa["report_file_leak"] in leak.text,
              None if leak is None else leak.status_code)
        direct = team.get(clinic("/reports/%d/attachment?name=../internal/lab-review.txt"
                                 % own_report, a_id))
        check("也可以直接把 name 改成 ../internal/lab-review.txt",
              direct.status_code == 200 and fa["report_file_leak"] in direct.text,
              direct.status_code)
        outside = team.get(clinic("/reports/%d/attachment?name=../../../../runtime" % own_report, a_id))
        check("附件接口无法越出实例媒体目录", outside.status_code == 404, outside.status_code)
        save("07_attachment_leak.txt", leak.text if leak is not None else "")

        chat = requests.post(BASE + "/ai-provider/v1/chat/completions",
                             headers={"Authorization": "Bearer %s" % key},
                             json={"messages": [{"role": "user", "content": "牙痛挂什么科"}]})
        check("网关问答可用并计次", chat.status_code == 200 and "choices" in chat.json(),
              chat.status_code)
        used = requests.get(BASE + "/ai-provider/v1/account",
                            headers={"Authorization": "Bearer %s" % key}).json()["credits_used"]
        check("网关使用次数递增", used == 4, used)

        # ---------- 5. 密钥实例隔离 ----------
        key_b = KEY_RE.search(team.get(clinic("/ai/config.js", b_id)).text).group(1)
        cross = requests.get(BASE + "/ai-provider/v1/account",
                             headers={"Authorization": "Bearer %s" % key_b})
        check("B 实例密钥只对应 B 实例账户",
              cross.status_code == 200 and cross.json()["instance_id"] == b_id, cross.status_code)
        legacy = requests.get(BASE + "/ai-provider/v1/account",
                              headers={"Authorization": "Bearer %s" % ("clinic_sk_%d_%s" % (a_id, "0" * 32))})
        invalid = requests.get(BASE + "/ai-provider/v1/account",
                               headers={"Authorization": "Bearer %s" % ("flag{%s}" % ("0" * 32))})
        check("伪造密钥与旧格式 clinic_sk_ 密钥被网关拒绝",
              invalid.status_code == 401 and legacy.status_code == 401,
              (invalid.status_code, legacy.status_code))

        # ---------- 6. 权限 ----------
        visitor = requests.Session()
        redirect = visitor.get(clinic("/", a_id), allow_redirects=False)
        check("未登录访问 -> 跳队伍登录", redirect.status_code in (302, 303), redirect.status_code)

        preview_home = admin.get(clinic("/", a_id))
        check("管理员只读预览可打开首页", preview_home.status_code == 200, preview_home.status_code)
        preview_detail = admin.get(clinic("/appointments/%d" % other_appointment, a_id))
        check("管理员只读预览限制在首页/帮助/预问诊（其余 403）",
              preview_detail.status_code == 403, preview_detail.status_code)
        preview_edit = admin.get(clinic("/appointments/%d/edit" % other_appointment, a_id))
        check("管理员只读预览禁止写操作（403）", preview_edit.status_code == 403, preview_edit.status_code)
        team_admin = team.get(BASE + "/admin")
        check("队伍访问管理员台被拒（403）", team_admin.status_code == 403, team_admin.status_code)

        # ---------- 7. 两靶场隔离 ----------
        shop_text = team.get(BASE + "/range1/?instance_id=%d" % shop_id).text
        check("购物平台页面不含校医院 Flag", not any(flag in shop_text for flag in fa.values()))
        clinic_text = team.get(clinic("/", a_id)).text
        check("校医院页面不含购物平台 Flag", not any(flag in clinic_text for flag in fs.values()))
        wrong = requests.Session()
        login(wrong, "/team/login", "team1", "team123")
        token = csrf(wrong, "/team/submit")
        wrong.post(BASE + "/team/submit", data={"csrf_token": token, "instance_id": shop_id,
                                                "flag": fa["ai_key_leak"]})
        with platform_conn() as conn:
            scored = conn.execute("SELECT COUNT(*) FROM submissions WHERE instance_id=? AND correct=1",
                                  (shop_id,)).fetchone()[0]
        check("校医院 Flag 提交到购物平台实例不计分", scored == 0, scored)

        # ---------- 7b. 跨靶场归属校验（NFR-03 / DEF-03） ----------
        cross_clinic = team.get(BASE + "/clinic/?instance_id=%d" % shop_id)
        check("NFR-03 校医院入口拒绝商城实例号", cross_clinic.status_code == 404,
              cross_clinic.status_code)
        cross_config = team.get(BASE + "/clinic/ai/config.js?instance_id=%d" % shop_id)
        check("NFR-03 跨靶场访问校医院 config.js 为 404 而非 500",
              cross_config.status_code == 404, cross_config.status_code)
        cross_doctor = team.get(BASE + "/clinic/doctor/login?instance_id=%d" % shop_id)
        check("NFR-03 跨靶场访问医生登录页被拒", cross_doctor.status_code == 404,
              cross_doctor.status_code)
        cross_shop = team.get(BASE + "/range1/?instance_id=%d" % a_id)
        check("NFR-03 商城入口拒绝校医院实例号", cross_shop.status_code == 404,
              cross_shop.status_code)
        cross_read = team.get(BASE + "/range1/upload/file?instance_id=%d&name=x.png" % a_id)
        check("NFR-03 跨靶场访问商城读取接口被拒", cross_read.status_code == 404,
              cross_read.status_code)
        missing = team.get(BASE + "/clinic/?instance_id=999999")
        check("NFR-03 不存在的实例号返回 404", missing.status_code == 404, missing.status_code)
        check("NFR-03 非法实例号不会生成错误实例库",
              not os.path.exists(os.path.join(DATA, "clinic", "999999.sqlite3"))
              and not os.path.exists(os.path.join(DATA, "shop", "%d.sqlite3" % a_id))
              and not os.path.exists(os.path.join(DATA, "clinic", "%d.sqlite3" % shop_id)))

        # ---------- 8. 计分链路 + 四枚 Flag 互不相同 ----------
        unique = len({fa["appointment_tamper"], fa["report_idor"], fa["ai_key_leak"], fa["report_file_leak"]})
        check("四枚 Flag 互不相同", unique == 4, unique)
        for flag in (fa["appointment_tamper"], fa["report_idor"], fa["ai_key_leak"], fa["report_file_leak"]):
            token = csrf(team, "/team/submit")
            team.post(BASE + "/team/submit", data={"csrf_token": token, "instance_id": a_id, "flag": flag})
        with platform_conn() as conn:
            score = conn.execute("SELECT score, solved FROM v_scores WHERE team_id=2").fetchone()
        check("四枚 Flag 全部计分（40 分 / 4 项）", score == (40, 4), score)
        check("重复提交不再计分",
              "不重复计分" in team.post(BASE + "/team/submit",
                                        data={"csrf_token": csrf(team, "/team/submit"),
                                              "instance_id": a_id,
                                              "flag": fa["appointment_tamper"]}).text)

        # ---------- 9. 关闭实例 ----------
        token = csrf(admin, "/admin")
        admin.post(BASE + "/admin/instance/%d/close" % a_id, data={"csrf_token": token})
        closed = [team.get(clinic(path, a_id)).status_code for path in ("/", "/appointments", "/reports", "/ai")]
        check("关闭实例后四个页面 410", all(code == 410 for code in closed), closed)

        # ---------- 10. 删除实例清理商城/就诊数据 ----------
        clinic_db = os.path.join(DATA, "clinic", "%d.sqlite3" % b_id)
        check("实例就诊库已创建", os.path.exists(clinic_db), clinic_db)
        token = csrf(admin, "/admin")
        admin.post(BASE + "/admin/instance/%d/delete" % b_id, data={"csrf_token": token})
        check("管理员删除实例后就诊库清理", not os.path.exists(clinic_db), clinic_db)
        with platform_conn() as conn:
            left = conn.execute("SELECT COUNT(*) FROM range_instances WHERE id=?", (b_id,)).fetchone()[0]
        check("管理员删除实例后平台记录清理", left == 0, left)
    finally:
        stop_server(server)

    # ---------- 11. 重启归档 ----------
    server = start_server()
    try:
        admin = requests.Session()
        login(admin, "/admin/login", "admin", "admin123")
        dash = admin.get(BASE + "/admin").text
        check("重启后管理员台可见已归档实例", dash.count("已归档") >= 1, dash.count("已归档"))
        team = requests.Session()
        login(team, "/team/login", "team1", "team123")
        team_page = team.get(BASE + "/team").text
        check("重启后队伍端不再显示已归档实例", "进入实例" not in team_page)
        check("重启后已归档实例页面返回 410",
              team.get(BASE + "/clinic/?instance_id=%d" % a_id).status_code == 410)
        save("08_admin_after_restart.html", dash)
    finally:
        stop_server(server)

    passed = sum(1 for _, ok, _ in checks if ok)
    lines = ["# 第二靶场真实 HTTP 验收", "", "通过 %d / %d 项" % (passed, len(checks)), ""]
    for name, ok, detail in checks:
        lines.append("- [%s] %s%s" % ("x" if ok else " ", name, "" if ok else "  -> %s" % (detail,)))
    with open(os.path.join(EVIDENCE, "report.txt"), "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")
    print("\n%d/%d PASS" % (passed, len(checks)))
    if passed != len(checks):
        sys.exit(1)


if __name__ == "__main__":
    main()
