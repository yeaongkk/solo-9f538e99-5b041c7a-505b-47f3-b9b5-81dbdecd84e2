"""SMTP 投递演练台：Flask 网页 + 内嵌本地收信端。

运行：python3 app.py  （网页默认 5000 端口，收信端默认 2525 端口）
"""
import os
import re
import threading

from flask import (Flask, abort, flash, redirect, render_template, request,
                   url_for)

from db import get_db, init_db
from delivery import run_round
from smtp_receiver import BEHAVIOR_LABELS, BEHAVIORS, start_receiver

PORT = int(os.environ.get("PORT", "5000"))
SMTP_HOST = os.environ.get("SMTP_HOST", "0.0.0.0")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "2525"))
SMTP_TARGET_HOST = os.environ.get("SMTP_TARGET_HOST", "127.0.0.1")
SMTP_TARGET_PORT = int(os.environ.get("SMTP_TARGET_PORT", str(SMTP_PORT)))

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "smtp-drill-secret")

STATE_LABELS = {
    "pending": "待投",
    "unverified": "待核实",
    "delivered": "已收妥",
    "rejected": "永久拒收",
}
RESULT_LABELS = {
    "delivered": "收妥（250）",
    "reply_lost": "答复丢失（计一份，转待核实）",
    "tempfail": "暂拒（4xx，下轮再试）",
    "permfail": "永久拒收（5xx，不再投）",
    "error": "连接/协议错误（保持待投）",
    "skipped": "本轮未投",
    "verified_delivered": "人工核实：确认收妥",
    "verified_missing": "人工核实：证实未收到，恢复待投",
}

init_db()
_receiver_lock = threading.Lock()
_receiver_started = False


def ensure_receiver():
    global _receiver_started
    with _receiver_lock:
        if not _receiver_started:
            start_receiver(SMTP_HOST, SMTP_PORT)
            _receiver_started = True


def _parse_addresses(raw):
    parts = re.split(r"[\s,;]+", raw.strip())
    addrs, seen = [], set()
    for p in parts:
        if p and p not in seen:
            seen.add(p)
            addrs.append(p)
    return addrs


@app.route("/")
def index():
    with get_db() as conn:
        messages = conn.execute(
            """
            SELECT m.*,
              SUM(CASE WHEN r.state='pending'    THEN 1 ELSE 0 END) AS pending,
              SUM(CASE WHEN r.state='unverified' THEN 1 ELSE 0 END) AS unverified,
              SUM(CASE WHEN r.state='delivered'  THEN 1 ELSE 0 END) AS delivered,
              SUM(CASE WHEN r.state='rejected'   THEN 1 ELSE 0 END) AS rejected
            FROM messages m LEFT JOIN recipients r ON r.message_id = m.id
            GROUP BY m.id ORDER BY m.id DESC
            """
        ).fetchall()
    return render_template("index.html", messages=messages,
                           state_labels=STATE_LABELS)


@app.post("/messages")
def create_message():
    body = request.form.get("body", "").strip()
    addresses = _parse_addresses(request.form.get("addresses", ""))
    try:
        max_copies = int(request.form.get("max_copies", ""))
        unverified_limit = int(request.form.get("unverified_limit", ""))
    except ValueError:
        flash("份数与上限必须是整数")
        return redirect(url_for("index"))
    if not body:
        flash("正文不能为空")
        return redirect(url_for("index"))
    if not addresses:
        flash("至少填写一个收件地址")
        return redirect(url_for("index"))
    if max_copies < 1:
        flash("本轮最多发送的正文份数至少为 1")
        return redirect(url_for("index"))
    if unverified_limit < 0:
        flash("待核实地址数上限不能为负")
        return redirect(url_for("index"))
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO messages (body, max_copies, unverified_limit)"
            " VALUES (?,?,?)",
            (body, max_copies, unverified_limit),
        )
        mid = cur.lastrowid
        for a in addresses:
            conn.execute(
                "INSERT INTO recipients (message_id, address) VALUES (?,?)",
                (mid, a),
            )
    flash("信件已登记：%d 个收件地址，本轮份数额度 %d，待核实上限 %d"
          % (len(addresses), max_copies, unverified_limit))
    return redirect(url_for("message_detail", message_id=mid))


@app.route("/messages/<int:message_id>")
def message_detail(message_id):
    with get_db() as conn:
        msg = conn.execute(
            "SELECT * FROM messages WHERE id=?", (message_id,)).fetchone()
        if msg is None:
            abort(404)
        recipients = conn.execute(
            "SELECT * FROM recipients WHERE message_id=? ORDER BY id",
            (message_id,)).fetchall()
        rounds = conn.execute(
            "SELECT * FROM rounds WHERE message_id=? ORDER BY id DESC",
            (message_id,)).fetchall()
        results = conn.execute(
            "SELECT rr.* FROM round_results rr"
            " JOIN rounds ro ON ro.id = rr.round_id"
            " WHERE ro.message_id=? ORDER BY rr.id",
            (message_id,)).fetchall()
        # 给每个待核实地址查一条实收记录对照，供值班员人工判断
        received_hints = {}
        for r in recipients:
            if r["state"] == "unverified":
                row = conn.execute(
                    "SELECT COUNT(*) AS c, MAX(received_at) AS last"
                    " FROM received_log WHERE address=? AND body=?",
                    (r["address"], msg["body"])).fetchone()
                received_hints[r["id"]] = row
    results_by_round = {}
    for rr in results:
        results_by_round.setdefault(rr["round_id"], []).append(rr)
    return render_template(
        "message.html", msg=msg, recipients=recipients, rounds=rounds,
        results_by_round=results_by_round, received_hints=received_hints,
        state_labels=STATE_LABELS, result_labels=RESULT_LABELS,
        target="%s:%d" % (SMTP_TARGET_HOST, SMTP_TARGET_PORT))


@app.post("/messages/<int:message_id>/rounds")
def start_round(message_id):
    try:
        info = run_round(message_id, SMTP_TARGET_HOST, SMTP_TARGET_PORT)
        text = "第 %d 轮完成：本轮发送正文 %d 份（尝试 %d/%d 个待投地址）" % (
            info["round_id"], info["copies_sent"], info["attempted"],
            info["pending_total"])
        if info["stop_reason"]:
            text += "；" + info["stop_reason"]
        flash(text)
    except Exception as e:  # 演练台：把错误亮给值班员
        flash("本轮投递失败：%s" % e)
    return redirect(url_for("message_detail", message_id=message_id) + "#rounds")


@app.post("/messages/<int:message_id>/settings")
def update_settings(message_id):
    try:
        max_copies = int(request.form.get("max_copies", ""))
        unverified_limit = int(request.form.get("unverified_limit", ""))
    except ValueError:
        flash("份数与上限必须是整数")
        return redirect(url_for("message_detail", message_id=message_id))
    if max_copies < 1 or unverified_limit < 0:
        flash("份数至少为 1，待核实上限不能为负")
        return redirect(url_for("message_detail", message_id=message_id))
    with get_db() as conn:
        conn.execute(
            "UPDATE messages SET max_copies=?, unverified_limit=? WHERE id=?",
            (max_copies, unverified_limit, message_id))
    flash("额度设置已更新")
    return redirect(url_for("message_detail", message_id=message_id))


@app.post("/recipients/<int:recipient_id>/verify")
def verify_recipient(recipient_id):
    action = request.form.get("action")
    with get_db() as conn:
        r = conn.execute(
            "SELECT * FROM recipients WHERE id=?", (recipient_id,)).fetchone()
        if r is None:
            abort(404)
        mid = r["message_id"]
        if r["state"] != "unverified":
            flash("只有待核实地址才能做核实操作")
        elif action == "delivered":
            conn.execute(
                "UPDATE recipients SET state='delivered',"
                " last_result='verified_delivered' WHERE id=?",
                (recipient_id,))
            flash("%s 已对照实收记录确认收妥，不再投递" % r["address"])
        elif action == "pending":
            conn.execute(
                "UPDATE recipients SET state='pending',"
                " last_result='verified_missing' WHERE id=?",
                (recipient_id,))
            flash("%s 证实未收到，已恢复待投" % r["address"])
        else:
            flash("未知核实动作")
    return redirect(url_for("message_detail", message_id=mid))


@app.route("/receiver")
def receiver_page():
    with get_db() as conn:
        rules = conn.execute(
            "SELECT * FROM receiver_rules ORDER BY address='*', address"
        ).fetchall()
        log = conn.execute(
            "SELECT * FROM received_log ORDER BY id DESC LIMIT 200").fetchall()
    return render_template(
        "receiver.html", rules=rules, log=log, behaviors=BEHAVIORS,
        behavior_labels=BEHAVIOR_LABELS, smtp_port=SMTP_PORT)


@app.post("/receiver/rules")
def save_rule():
    address = request.form.get("address", "").strip()
    behavior = request.form.get("behavior", "")
    if not address:
        flash("地址不能为空（用 * 表示默认规则）")
        return redirect(url_for("receiver_page"))
    if behavior not in BEHAVIORS:
        flash("未知行为：%s" % behavior)
        return redirect(url_for("receiver_page"))
    with get_db() as conn:
        conn.execute(
            "INSERT INTO receiver_rules (address, behavior) VALUES (?,?)"
            " ON CONFLICT(address) DO UPDATE SET behavior=excluded.behavior",
            (address, behavior))
    flash("规则已保存：%s → %s" % (address, BEHAVIOR_LABELS[behavior]))
    return redirect(url_for("receiver_page"))


@app.post("/receiver/rules/<int:rule_id>/delete")
def delete_rule(rule_id):
    with get_db() as conn:
        conn.execute("DELETE FROM receiver_rules WHERE id=?", (rule_id,))
    flash("规则已删除")
    return redirect(url_for("receiver_page"))


ensure_receiver()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT, threaded=True, use_reloader=False)
