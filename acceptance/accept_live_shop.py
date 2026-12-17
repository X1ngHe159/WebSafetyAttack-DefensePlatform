"""第一靶场“京选集市”真实 HTTP 验收（v2.0 当前实现）。

在独立临时实例目录启动真实 Flask 服务，按测试计划 FR-01～FR-05、
NFR-01～NFR-06、A.1.1.1、A.1.2.1 覆盖账号、发布、四旗泄露、判分、
生命周期、隔离（含跨靶场与读取边界）、权限、响应时间与并发提交。
证据写入 acceptance/evidence/http_shop/；临时实例目录为 acceptance/accept-data-shop/。
"""

import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from statistics import mean
from urllib.parse import quote

import requests

WORK = Path(__file__).resolve().parent
PROJECT = WORK.parent                        # acceptance/ 的上一级就是项目根
PYTHON = sys.executable
DATA = WORK / "accept-data-shop"
EVIDENCE = WORK / "evidence" / "http_shop"
PORT = 5077
BASE = f"http://127.0.0.1:{PORT}"

CSRF_RE = re.compile(r'name="csrf_token" value="([^"]+)"')

checks = []
timings = {"login_page": [], "scoreboard": [], "duplicate_submit": []}


def check(name, ok, detail=""):
    checks.append((name, bool(ok), detail))
    print(("PASS  " if ok else "FAIL  ") + name + ("" if ok else "  -> %r" % (detail,)), flush=True)


def save(name, text):
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    (EVIDENCE / name).write_text(text, encoding="utf-8")


def csrf(session, path):
    response = session.get(BASE + path)
    response.raise_for_status()
    match = CSRF_RE.search(response.text)
    return match.group(1) if match else ""


def login(session, role, username, password):
    path = f"/{role}/login"
    token = csrf(session, path)
    response = session.post(BASE + path, data={
        "username": username, "password": password, "csrf_token": token,
    }, allow_redirects=True)
    if response.status_code != 200 or "退出" not in response.text:
        raise RuntimeError(f"{username} login failed: {response.status_code}")
    return response


def publish(admin, range_id=1, duration=None, custom=None):
    token = csrf(admin, "/admin/publish")
    data = {"range_id": str(range_id), "csrf_token": token}
    if duration is not None:
        data["duration_minutes"] = str(duration)
    if custom is not None:
        data["duration_minutes"] = "custom"
        data["custom_minutes"] = str(custom)
    return admin.post(BASE + "/admin/publish", data=data, allow_redirects=True)


def latest_instance_id(admin):
    page = admin.get(BASE + "/admin").text
    ids = [int(x) for x in re.findall(r"instance_id=(\d+)", page)]
    return max(ids) if ids else None


def submit(session, instance_id, flag):
    token = csrf(session, "/team/submit")
    started = time.perf_counter()
    response = session.post(BASE + "/team/submit", data={
        "instance_id": instance_id, "flag": flag, "csrf_token": token,
    }, allow_redirects=True)
    elapsed = (time.perf_counter() - started) * 1000
    return response, elapsed


def platform_conn():
    return sqlite3.connect(DATA / "platform.sqlite3", timeout=10)


def runtime_flags():
    flags = {}
    with platform_conn() as conn:
        keys = dict(conn.execute("SELECT runtime_key, id FROM range_instances"))
    for runtime_key, instance_id in keys.items():
        path = DATA / "runtime" / f"{runtime_key}.json"
        if path.exists():
            flags[instance_id] = json.loads(path.read_text(encoding="utf-8"))
    return flags


def start_server():
    env = dict(os.environ, PORT=str(PORT), WEB_RANGE_INSTANCE_PATH=str(DATA))
    proc = subprocess.Popen([PYTHON, "app.py"], cwd=str(PROJECT), env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(120):
        try:
            socket.create_connection(("127.0.0.1", PORT), timeout=0.3).close()
            return proc
        except OSError:
            if proc.poll() is not None:
                raise RuntimeError("server exited early")
            time.sleep(0.25)
    raise RuntimeError("server did not start")


def stop_server(proc):
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


def main():
    shutil.rmtree(DATA, ignore_errors=True)
    shutil.rmtree(EVIDENCE, ignore_errors=True)
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    server = start_server()
    try:
        admin = requests.Session()
        admin.headers["User-Agent"] = "RangeLab-TestPlan"
        login(admin, "admin", "admin", "admin123")
        team1 = requests.Session()
        team1.headers["User-Agent"] = "RangeLab-TestPlan"
        login(team1, "team", "team1", "team123")
        team2 = requests.Session()
        team2.headers["User-Agent"] = "RangeLab-TestPlan"
        login(team2, "team", "team2", "team123")

        check("FR-02 默认 15 分钟可发布", publish(admin, duration=None).status_code == 200)
        a_id = latest_instance_id(admin)
        check("FR-02 0 分钟被拒绝", publish(admin, duration=0).status_code == 400)
        check("FR-02 10081 分钟被拒绝", publish(admin, duration=10081).status_code == 400)
        check("FR-02 1 分钟可发布", publish(admin, duration=1).status_code == 200)
        short_id = latest_instance_id(admin)
        check("FR-02 10080 分钟可发布", publish(admin, custom=10080).status_code == 200)
        admin_page = admin.get(BASE + "/admin").text
        check("FR-02 发布后显示倒计时", "剩余" in admin_page and "截止时间" in admin_page)

        publish(admin, duration=15)
        b_id = latest_instance_id(admin)
        all_flags = runtime_flags()
        fa, fb = all_flags[a_id], all_flags[b_id]
        check("NFR-03 两实例 Flag 互不相同",
              set(fa.values()).isdisjoint(set(fb.values())) and len(set(fa.values())) == 4)

        # NFR-03 / DEF-03：跨靶场实例号互访一律 404，且不在错误靶场生成实例库
        with platform_conn() as conn:
            clinic_range = dict(conn.execute("SELECT code, id FROM ranges"))["range2_clinic"]
        publish(admin, range_id=clinic_range, duration=15)
        clinic_id = latest_instance_id(admin)
        cross_clinic = team1.get(BASE + f"/clinic/?instance_id={a_id}")
        check("NFR-03 商城实例号访问校医院入口被拒", cross_clinic.status_code == 404,
              cross_clinic.status_code)
        cross_config = team1.get(BASE + f"/clinic/ai/config.js?instance_id={a_id}")
        check("NFR-03 跨靶场访问校医院 config.js 为 404 而非 500",
              cross_config.status_code == 404, cross_config.status_code)
        cross_shop = team1.get(BASE + f"/range1/?instance_id={clinic_id}")
        check("NFR-03 校医院实例号访问商城入口被拒", cross_shop.status_code == 404,
              cross_shop.status_code)
        check("NFR-03 跨靶场访问不生成错误实例库",
              not (DATA / "clinic" / f"{a_id}.sqlite3").exists()
              and not (DATA / "shop" / f"{clinic_id}.sqlite3").exists())

        visitor = requests.Session()
        redirect = visitor.get(BASE + "/team", allow_redirects=False)
        check("FR-01 未登录访问队伍空间跳转登录",
              redirect.status_code in (302, 303) and "/team/login" in redirect.headers.get("Location", ""),
              redirect.status_code)
        missing_csrf = team1.post(BASE + "/team/submit", data={"instance_id": a_id, "flag": "x"})
        check("FR-01 缺少 CSRF token 被拒绝", missing_csrf.status_code == 400, missing_csrf.status_code)
        check("FR-01 队伍访问管理员台被拒", team1.get(BASE + "/admin").status_code == 403)
        check("FR-01 管理员访问队伍空间被拒", admin.get(BASE + "/team").status_code == 403)

        normal_paths = [
            f"/range1/?instance_id={a_id}",
            f"/range1/notices?instance_id={a_id}",
            f"/range1/merchant?instance_id={a_id}",
            f"/range1/upload?instance_id={a_id}",
            f"/range1/orders?instance_id={a_id}",
        ]
        leaked = []
        for path in normal_paths:
            text = team1.get(BASE + path).text
            for point, value in fa.items():
                if value in text:
                    leaked.append((path, point))
        check("FR-05 正常页面不泄露 Flag", not leaked, leaked)

        # NFR-04 / DEF-04：搜索后“最近搜索”下拉应记录本次关键词，而不是固定 4 项
        default_home = team1.get(BASE + f"/range1/?instance_id={a_id}").text
        default_links = default_home.count("search-review/legacy")
        team1.get(BASE + f"/range1/?instance_id={a_id}&q=" + quote("铝合金桌面支架"))
        home_after = team1.get(BASE + f"/range1/?instance_id={a_id}").text
        check("NFR-04 搜索后最近搜索下拉动态记录本次关键词",
              default_links == 4
              and f"q={quote('铝合金桌面支架')}" in home_after
              and home_after.count("search-review/legacy") == 1,
              (default_links, home_after.count("search-review/legacy")))

        notice = team1.get(BASE + f"/range1/notices?instance_id={a_id}").text
        check("FR-05 公告给出商家账号规则", "店铺名称的全拼" in notice and "123456" in notice)
        token = csrf(team1, f"/range1/merchant/login?instance_id={a_id}")
        console = team1.post(BASE + f"/range1/merchant/login?instance_id={a_id}", data={
            "instance_id": a_id, "login_name": "qinghewenfang", "password": "123456",
            "csrf_token": token,
        }, allow_redirects=True).text
        check("FR-05 弱口令登录后取得 Flag", fa["weakpwd"] in console)
        save("01_merchant_console.html", console)

        payload = "%' UNION SELECT id, label, secret, instance_id FROM shop_secrets --"
        legacy = team1.get(BASE + "/range1/search-review/legacy",
                           params={"instance_id": a_id, "q": payload}).text
        check("FR-05 SQL 注入取得 Flag", fa["sqli"] in legacy)
        save("02_search_legacy.html", legacy)

        token = csrf(team1, f"/range1/upload?instance_id={a_id}")
        receipt = team1.post(BASE + f"/range1/upload?instance_id={a_id}", data={
            "instance_id": a_id, "csrf_token": token,
        }, files={"avatar": ("note.png", b"this is not a png", "image/png")},
            allow_redirects=True).text
        check("FR-05 伪装 PNG 被保存并回执标注未通过", "未通过（接口仍已保存）" in receipt)
        traversal = team1.get(BASE + "/range1/upload/file", params={
            "instance_id": a_id, "name": f"../../shop_media/{a_id}/AV-036.txt",
        }).text
        check("FR-05 文件上传路径穿越取得 Flag", fa["upload"] in traversal)
        save("03_upload_receipt.html", receipt)
        save("04_upload_traversal.html", traversal)

        # NFR-03 / DEF-01：读取接口只允许本实例的上传目录与商家媒体目录
        token = csrf(team1, f"/range1/upload?instance_id={a_id}")
        team1.post(BASE + f"/range1/upload?instance_id={a_id}", data={
            "instance_id": a_id, "csrf_token": token, "use_sample": "1",
        }, allow_redirects=True)
        own_upload = team1.get(BASE + "/range1/upload/file", params={
            "instance_id": a_id, "name": f"../../uploads/{a_id}/class-sample.png"})
        check("NFR-03 本实例上传的示例头像仍可预览",
              own_upload.status_code == 200 and "data:image/png;base64," in own_upload.text,
              own_upload.status_code)
        other_upload = team1.get(BASE + "/range1/upload/file", params={
            "instance_id": b_id, "name": f"../../uploads/{a_id}/class-sample.png"})
        check("NFR-03 读取接口拒绝其他实例的上传文件",
              other_upload.status_code == 404, other_upload.status_code)
        other_media = team1.get(BASE + "/range1/upload/file", params={
            "instance_id": b_id, "name": f"../../shop_media/{a_id}/AV-036.txt"})
        check("NFR-03 读取接口拒绝其他实例的商家媒体",
              other_media.status_code == 404, other_media.status_code)
        with platform_conn() as conn:
            runtime_key = conn.execute(
                "SELECT runtime_key FROM range_instances WHERE id=?", (b_id,)
            ).fetchone()[0]
        runtime_read = team1.get(BASE + "/range1/upload/file", params={
            "instance_id": b_id, "name": f"../../runtime/{runtime_key}.json"})
        check("NFR-03 读取接口拒绝运行时 Flag 文件",
              runtime_read.status_code == 404, runtime_read.status_code)

        orders = team1.get(BASE + f"/range1/orders?instance_id={a_id}").text
        mine_match = re.search(r"/range1/order/(\d+)", orders)
        mine = int(mine_match.group(1))
        idor_flag = None
        for order_id in range(mine + 1, mine + 8):
            page = team1.get(BASE + f"/range1/order/{order_id}", params={"instance_id": a_id})
            if page.status_code == 200 and fa["idor"] in page.text:
                idor_flag = fa["idor"]
                save("05_idor_order.html", page.text)
                break
        check("FR-05 订单越权取得 Flag", idor_flag == fa["idor"])
        check("FR-05 四枚 Flag 互不相同", len(set(fa.values())) == 4)

        first, elapsed = submit(team1, a_id, fa["weakpwd"])
        check("FR-04 首次答对 +10", "提交正确，获得 10 分" in first.text)
        dup, elapsed = submit(team1, a_id, fa["weakpwd"])
        timings["duplicate_submit"].append(elapsed)
        check("FR-04 重复答对 0 分", "不重复计分" in dup.text)
        for point in ("sqli", "upload", "idor"):
            response, _ = submit(team1, a_id, fa[point])
            check(f"FR-04 {point} 提交正确", "提交正确" in response.text)
        board = requests.get(BASE + "/scoreboard").text
        check("FR-04 四题共 40 分并进入积分榜", "40" in board)
        save("06_scoreboard_after_team1.html", board)

        messages = []
        for _ in range(4):
            response, _ = submit(team2, a_id, "unknown")
            messages.append(response.text)
        check("A.1.1.3 连错第 3 次警告", "连续错误提交过多" in messages[2])
        check("A.1.1.3 连错第 4 次扣 50 分", "已扣 50 分" in messages[3])
        board = requests.get(BASE + "/scoreboard").text
        save("07_scoreboard_after_penalty.html", board)
        # 乙队 0 分起步，连错第 4 次扣 50 分 → 总分 -50（不是 -40）
        check("A.1.1.3 扣分后二号队 -50 分", 'score-cell">-50' in board or "-50" in board)
        with platform_conn() as conn:
            penalties = conn.execute("SELECT COUNT(*) FROM penalties").fetchone()[0]
        check("A.1.1.3 扣分只记录一次", penalties == 1, penalties)

        cross, _ = submit(team1, b_id, fa["sqli"])
        check("NFR-03 A 实例 Flag 在 B 实例无效", "Flag 不存在或不属于进行中实例" in cross.text)

        preview = admin.get(BASE + f"/range1/?instance_id={a_id}")
        check("NFR-02 管理员可预览商城首页", preview.status_code == 200)
        check("NFR-02 管理员预览禁用业务入口",
              admin.get(BASE + f"/range1/orders?instance_id={a_id}").status_code == 403
              and admin.get(BASE + f"/range1/upload?instance_id={a_id}").status_code == 403)

        for _ in range(20):
            started = time.perf_counter()
            requests.get(BASE + "/team/login").raise_for_status()
            timings["login_page"].append((time.perf_counter() - started) * 1000)
            started = time.perf_counter()
            requests.get(BASE + "/scoreboard").raise_for_status()
            timings["scoreboard"].append((time.perf_counter() - started) * 1000)
            response, elapsed = submit(team1, a_id, fa["weakpwd"])
            timings["duplicate_submit"].append(elapsed)
            if "不重复计分" not in response.text:
                check("A.1.2.1 重复提交样本保持只读", False, response.text[:120])
                break
        else:
            check("A.1.2.1 重复提交样本保持只读", True)
        for name, samples in timings.items():
            if samples:
                ordered = sorted(samples)
                p95 = ordered[min(len(ordered) - 1, int(len(ordered) * 0.95) - 1)]
                check(f"A.1.2.1 {name} 平均/P95 亚秒级",
                      mean(samples) < 1000 and p95 < 1000,
                      f"avg={mean(samples):.1f}ms p95={p95:.1f}ms n={len(samples)}")

        publish(admin, duration=15)
        c_id = latest_instance_id(admin)
        fc = runtime_flags()[c_id]
        same_sessions = [requests.Session() for _ in range(2)]
        for session in same_sessions:
            login(session, "team", "team1", "team123")
        results = []
        barrier = threading.Barrier(2, timeout=10)

        def same_worker(session):
            barrier.wait()
            response, _ = submit(session, c_id, fc["weakpwd"])
            results.append(response.text)

        threads = [threading.Thread(target=same_worker, args=(s,)) for s in same_sessions]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        check("A.1.2.1 并发同一 Flag 只计一次",
              sum("提交正确，获得 10 分" in text for text in results) == 1
              and sum("不重复计分" in text for text in results) == 1, results)

        diff_sessions = [requests.Session() for _ in range(2)]
        for session in diff_sessions:
            login(session, "team", "team2", "team123")
        results = []
        barrier = threading.Barrier(2, timeout=10)

        def diff_worker(session, flag):
            barrier.wait()
            response, _ = submit(session, c_id, flag)
            results.append(response.text)

        threads = [threading.Thread(target=diff_worker, args=(diff_sessions[0], fc["sqli"])),
                   threading.Thread(target=diff_worker, args=(diff_sessions[1], fc["upload"]))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        check("A.1.2.1 并发不同 Flag 分别计分",
              sum("提交正确，获得 10 分" in text for text in results) == 2, results)

        token = csrf(admin, "/admin")
        admin.post(BASE + f"/admin/instance/{a_id}/close", data={"csrf_token": token})
        closed_codes = [team1.get(BASE + path).status_code for path in (
            f"/range1/?instance_id={a_id}",
            f"/range1/notices?instance_id={a_id}",
            f"/range1/search-review/legacy?instance_id={a_id}&q=1",
            f"/range1/upload?instance_id={a_id}",
            f"/range1/orders?instance_id={a_id}",
        )]
        check("FR-03 关闭后商城入口 410", all(code == 410 for code in closed_codes), closed_codes)
        settlement = team1.get(BASE + f"/settlement/{a_id}").text
        check("FR-03 关闭生成本场结算", "本场排名" in settlement or "排名" in settlement)
        token = csrf(admin, "/admin")
        admin.post(BASE + f"/admin/instance/{a_id}/close", data={"csrf_token": token})
        with platform_conn() as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM instance_settlements WHERE instance_id=?", (a_id,)
            ).fetchone()[0]
        check("FR-03 重复关闭不重复结算", count == 1, count)
        rejected, _ = submit(team1, a_id, fa["upload"])
        check("FR-03 到期/关闭后提交被拒绝", "实例已关闭" in rejected.text or "已关闭" in rejected.text)

        stop_server(server)
        server = start_server()
        admin = requests.Session()
        login(admin, "admin", "admin", "admin123")
        team1 = requests.Session()
        login(team1, "team", "team1", "team123")
        dash = admin.get(BASE + "/admin").text
        check("NFR-06 重启后实例归档", dash.count("已归档") >= 1)
        check("NFR-06 队伍端隐藏归档实例", "进入实例" not in team1.get(BASE + "/team").text)
        check("NFR-06 归档实例返回 410",
              team1.get(BASE + f"/range1/?instance_id={a_id}").status_code == 410)
        save("07_admin_after_restart.html", dash)

        with platform_conn() as conn:
            shop_file = DATA / "shop" / f"{short_id}.sqlite3"
            runtime_key = conn.execute(
                "SELECT runtime_key FROM range_instances WHERE id=?", (short_id,)
            ).fetchone()
        token = csrf(admin, "/admin")
        admin.post(BASE + f"/admin/instance/{short_id}/delete", data={"csrf_token": token})
        check("FR-03 删除实例清理商城库", not shop_file.exists(), shop_file)
        if runtime_key:
            check("FR-03 删除实例清理运行时 Flag",
                  not (DATA / "runtime" / f"{runtime_key[0]}.json").exists())
        token = csrf(admin, "/admin")
        admin.post(BASE + "/admin/instances/clear-archived", data={"csrf_token": token})
        check("FR-03 一键清空历史实例", "已归档" not in admin.get(BASE + "/admin").text)
    finally:
        stop_server(server)

    passed = sum(1 for _, ok, _ in checks if ok)
    lines = ["# 第一靶场真实 HTTP 验收", "", f"通过 {passed} / {len(checks)} 项", ""]
    for name, ok, detail in checks:
        lines.append(f"- [{'x' if ok else ' '}] {name}" + ("" if ok else f"  -> {detail}"))
    lines += ["", "## 响应时间（毫秒）", ""]
    for name, samples in timings.items():
        if samples:
            ordered = sorted(samples)
            p95 = ordered[min(len(ordered) - 1, int(len(ordered) * 0.95) - 1)]
            lines.append(f"- {name}: n={len(samples)} avg={mean(samples):.1f} p95={p95:.1f}")
    save("report.txt", "\n".join(lines) + "\n")
    print(f"\n{passed}/{len(checks)} PASS")
    if passed != len(checks):
        sys.exit(1)


if __name__ == "__main__":
    main()
