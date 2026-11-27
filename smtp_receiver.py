"""本地 SMTP 收信端：按网页配置的规则，在 RCPT TO 阶段暂拒/永久拒收，
或收妥正文后不给最终答复直接断开。实收的正文按“实际收件邮箱”记账，
供值班员对照核实（drop_silent 模拟收信端崩溃：收到正文但未落账）。

别名/组在 **每次 RCPT TO 获准的那一刻** 展开并记住结果：
- 收信规则仍按 SMTP 封套地址判断；
- 改组不需要等在途会话结束，只影响之后获准的 RCPT TO；
- 一次 DATA 中经别名或直投命中同一邮箱时，只记一条实收，
  命中的封套地址记入 received_envelopes。
"""
import socketserver
import threading

import aliases
from db import get_db

BEHAVIORS = ("accept", "tempfail", "permfail", "drop_after_data", "drop_silent")

BEHAVIOR_LABELS = {
    "accept": "正常收妥（回 250）",
    "tempfail": "RCPT TO 阶段暂拒（450）",
    "permfail": "RCPT TO 阶段永久拒收（550）",
    "drop_after_data": "收妥正文后断开（记账，不回 250）",
    "drop_silent": "收到正文未落账即断开（模拟崩溃，不记账）",
}

DROP_BEHAVIORS = ("drop_after_data", "drop_silent")


def behavior_for(address):
    """精确地址规则优先，其次 '*' 默认规则，都没有则正常收妥。"""
    with get_db() as conn:
        row = conn.execute(
            "SELECT behavior FROM receiver_rules WHERE address=?", (address,)
        ).fetchone()
        if row:
            return row["behavior"]
        row = conn.execute(
            "SELECT behavior FROM receiver_rules WHERE address='*'"
        ).fetchone()
        if row:
            return row["behavior"]
    return "accept"


def log_received(conn, mailbox, mail_from, body, behavior, reply_sent,
                 envelopes):
    """按实际收件邮箱记一条实收，并记下本次命中的全部封套地址。"""
    cur = conn.execute(
        "INSERT INTO received_log (mailbox, mail_from, body, behavior,"
        " reply_sent) VALUES (?,?,?,?,?)",
        (mailbox, mail_from, body, behavior, reply_sent),
    )
    received_id = cur.lastrowid
    for envelope in envelopes:
        conn.execute(
            "INSERT OR IGNORE INTO received_envelopes (received_id, envelope)"
            " VALUES (?,?)", (received_id, envelope))
    return received_id


def _extract_addr(line):
    """从 'MAIL FROM:<a@b>' / 'RCPT TO:<a@b>' 中取出地址。"""
    if ":" in line:
        line = line.split(":", 1)[1]
    return line.strip().strip("<>").split(" ")[0].strip()


class SMTPHandler(socketserver.StreamRequestHandler):
    timeout = 30

    def _reply(self, text):
        self.wfile.write((text + "\r\n").encode("utf-8"))
        self.wfile.flush()

    def _read_data(self):
        """读取 DATA 内容直到单独的 '.' 行；连接中断返回 None。"""
        lines = []
        while True:
            line = self.rfile.readline()
            if not line:
                return None
            line = line.rstrip(b"\r\n")
            if line == b".":
                return b"\r\n".join(lines)
            if line.startswith(b"."):
                line = line[1:]  # dot-unstuffing
            lines.append(line)

    def _expand(self, envelope):
        """RCPT TO 获准时确定实际收件邮箱；失败返回 (None, 原因)。"""
        with get_db() as conn:
            result = aliases.expand_address(conn, envelope)
        if result["status"] == "not_found":
            return [result["input"]], None  # 不是组，按直投邮箱
        if result["status"] != "ok":
            return None, result["error"]
        return result["mailboxes"], None

    def handle(self):
        self._reply("220 drill-receiver SMTP ready")
        mail_from = None
        # 每个获准的 RCPT：封套地址、规则、获准当时展开出的邮箱
        rcpts = []
        while True:
            try:
                raw = self.rfile.readline()
            except (ConnectionResetError, BrokenPipeError, OSError):
                return
            if not raw:
                return
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            cmd = line.split(" ", 1)[0].upper()

            if cmd in ("HELO", "EHLO"):
                self._reply("250 drill-receiver greets you")
            elif cmd == "MAIL":
                mail_from = _extract_addr(line)
                rcpts = []
                self._reply("250 OK")
            elif cmd == "RCPT":
                addr = _extract_addr(line)
                behavior = behavior_for(addr)
                if behavior == "tempfail":
                    self._reply("450 Mailbox temporarily unavailable, try later")
                    continue
                if behavior == "permfail":
                    self._reply("550 Mailbox unavailable, rejected")
                    continue
                mailboxes, error = self._expand(addr)
                if mailboxes is None:
                    self._reply("450 Recipient expansion failed: %s" % error)
                    continue
                rcpts.append({
                    "envelope": addr,
                    "behavior": behavior,
                    "mailboxes": mailboxes,
                })
                self._reply("250 OK")
            elif cmd == "DATA":
                if not rcpts:
                    self._reply("503 Need RCPT TO first")
                    continue
                self._reply("354 End data with <CR><LF>.<CR><LF>")
                data = self._read_data()
                if data is None:
                    return  # 正文传到一半连接断了，不完整不记账
                body = data.decode("utf-8", "replace")
                self._record(mail_from, body, rcpts)
                if any(r["behavior"] in DROP_BEHAVIORS for r in rcpts):
                    return  # 收妥正文后断开：不回最终 250，直接关连接
                self._reply("250 OK, message accepted")
                rcpts = []
                mail_from = None
            elif cmd == "RSET":
                rcpts = []
                mail_from = None
                self._reply("250 OK")
            elif cmd == "NOOP":
                self._reply("250 OK")
            elif cmd == "QUIT":
                self._reply("221 Bye")
                return
            else:
                self._reply("502 Command not implemented")

    def _record(self, mail_from, body, rcpts):
        """一次 DATA 按邮箱去重记账；删掉只经 drop_silent 命中的邮箱。"""
        will_drop = any(r["behavior"] in DROP_BEHAVIORS for r in rcpts)
        order = []
        merged = {}  # 归一化邮箱 -> {display, envelopes[], behaviors[]}
        for rcpt in rcpts:
            for mailbox in rcpt["mailboxes"]:
                key = mailbox.strip().lower()
                if key not in merged:
                    merged[key] = {
                        "mailbox": mailbox.strip(),
                        "envelopes": [],
                        "behaviors": [],
                    }
                    order.append(key)
                entry = merged[key]
                entry["behaviors"].append(rcpt["behavior"])
                if rcpt["envelope"] not in entry["envelopes"]:
                    entry["envelopes"].append(rcpt["envelope"])

        with get_db() as conn:
            for key in order:
                entry = merged[key]
                # 只经 drop_silent（模拟崩溃）命中的邮箱视为未落账
                if all(b == "drop_silent" for b in entry["behaviors"]):
                    continue
                log_received(
                    conn, entry["mailbox"], mail_from, body,
                    entry["behaviors"][0], 0 if will_drop else 1,
                    entry["envelopes"],
                )


class ThreadedSMTPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def start_receiver(host, port):
    server = ThreadedSMTPServer((host, port), SMTPHandler)
    thread = threading.Thread(target=server.serve_forever,
                              kwargs={"poll_interval": 0.5}, daemon=True)
    thread.start()
    return server
