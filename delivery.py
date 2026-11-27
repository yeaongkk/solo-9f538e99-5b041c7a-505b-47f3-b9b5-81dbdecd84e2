"""投递轮次执行器。

规则：
- 只向本轮获准的地址（state=pending 待投）发正文；待核实/已收妥/永久拒收一律不投。
- 每发一封信之前做保守校验：假设这次 DATA 最终答复会丢失，
  则该地址将转为待核实——必须保证 当前待核实数 + 1 <= 上限，否则停投。
- 答复丢失照计一份正文；本轮正文份数达到 max_copies 即停。
- 暂拒地址保持待投下轮再试；收妥与永久拒收不再投。

注意：网络发送期间不持有数据库写事务（收信端线程也要写实收记录），
每次发送前后都用短事务读写，保守校验在发前基于最新库内状态进行。
收信端会按 RCPT TO 获准时的别名/组展开结果确定实际收件邮箱并去重记账；
一个封套地址展开成多个邮箱时，仍按一个封套地址计一次投递与份数。
"""
import threading

from db import get_db
from smtp_sender import send_one

_round_lock = threading.Lock()  # 同一时刻只跑一轮，避免并发破坏保守校验


def run_round(message_id, host, port):
    with _round_lock:
        with get_db() as conn:
            msg = conn.execute(
                "SELECT * FROM messages WHERE id=?", (message_id,)
            ).fetchone()
            if msg is None:
                raise ValueError("信件不存在: %s" % message_id)
            cur = conn.execute(
                "INSERT INTO rounds (message_id, max_copies, unverified_limit)"
                " VALUES (?,?,?)",
                (message_id, msg["max_copies"], msg["unverified_limit"]),
            )
            round_id = cur.lastrowid
            pending_ids = [row["id"] for row in conn.execute(
                "SELECT id FROM recipients WHERE message_id=?"
                " AND state='pending' ORDER BY id", (message_id,))]

        max_copies = msg["max_copies"]
        limit = msg["unverified_limit"]
        body = msg["body"]

        copies = 0
        stop_reason = None
        attempted_ids = set()
        for rid in pending_ids:
            if copies >= max_copies:
                stop_reason = "本轮正文份数额度已用尽（%d/%d）" % (
                    copies, max_copies)
                break
            # 发前读取最新状态做保守校验：即使这次收不到 DATA 最终答复
            # （该地址将转入待核实），待核实总数也不超限
            with get_db() as conn:
                fresh = conn.execute(
                    "SELECT * FROM recipients WHERE id=?", (rid,)).fetchone()
                unverified = conn.execute(
                    "SELECT COUNT(*) AS c FROM recipients"
                    " WHERE message_id=? AND state='unverified'",
                    (message_id,)).fetchone()["c"]
            if fresh is None or fresh["state"] != "pending":
                continue  # 轮次中途状态已变（如人工核实），不再属于本轮获准地址
            if unverified + 1 > limit:
                stop_reason = "待核实地址数将达上限（%d/%d），先核实再投" % (
                    unverified, limit)
                break

            result, copy_used, detail = send_one(
                host, port, fresh["address"], body)
            if copy_used:
                copies += 1

            if result == "delivered":
                new_state = "delivered"
            elif result == "reply_lost":
                new_state = "unverified"
            elif result == "permfail":
                new_state = "rejected"
            else:  # tempfail / error：保持待投，下轮再试
                new_state = "pending"

            with get_db() as conn:
                conn.execute(
                    "UPDATE recipients SET state=?, attempts=attempts+1,"
                    " last_result=?, last_attempt_at=datetime('now','localtime')"
                    " WHERE id=?",
                    (new_state, result, rid),
                )
                conn.execute(
                    "INSERT INTO round_results"
                    " (round_id, recipient_id, address, result, detail)"
                    " VALUES (?,?,?,?,?)",
                    (round_id, rid, fresh["address"], result, detail),
                )
            attempted_ids.add(rid)

        # 本轮未能轮到的待投地址也记入逐地址结果，便于值班员看清原因
        with get_db() as conn:
            for rid in pending_ids:
                if rid in attempted_ids:
                    continue
                row = conn.execute(
                    "SELECT address, state FROM recipients WHERE id=?",
                    (rid,)).fetchone()
                if row is None or row["state"] != "pending":
                    continue
                conn.execute(
                    "INSERT INTO round_results"
                    " (round_id, recipient_id, address, result, detail)"
                    " VALUES (?,?,?,?,?)",
                    (round_id, rid, row["address"], "skipped",
                     stop_reason or "未尝试"),
                )
            conn.execute(
                "UPDATE rounds SET copies_sent=?, stop_reason=?,"
                " finished_at=datetime('now','localtime') WHERE id=?",
                (copies, stop_reason, round_id),
            )
        return {
            "round_id": round_id,
            "copies_sent": copies,
            "stop_reason": stop_reason,
            "attempted": len(attempted_ids),
            "pending_total": len(pending_ids),
        }
