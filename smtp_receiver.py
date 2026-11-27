"""本地 SMTP 收信端：按网页配置的规则，在 RCPT TO 阶段暂拒/永久拒收，
或收妥正文后不给最终答复直接断开。实收的正文一律记入 received_log，
供值班员对照核实（drop_silent 模拟收信端崩溃：收到正文但未落账）。"""
import socketserver
import threading

from db import get_db

BEHAVIORS = ("accept", "tempfail", "permfail", "drop_after_data", "drop_silent")

BEHAVIOR_LABELS = {
    "accept": "正常收妥（回 250）",
    "tempfail": "RCPT TO 阶段暂拒（450）",
    "permfail": "RCPT TO 阶段永久拒收（550）",
    "drop_after_data": "收妥正文后断开（记账，不回 250）",
    "drop_silent": "收到正文未落账即断开（模拟崩溃，不记账）",
}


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


def log_received(address, mail_from, body, behavior, reply_sent):
    with get_db() as conn:
        conn.execute(
            "INSERT INTO received_log (address, mail_from, body, behavior, reply_sent)"
            " VALUES (?,?,?,?,?)",
            (address, mail_from, body, behavior, reply_sent),
        )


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

    def handle(self):
        self._reply("220 drill-receiver SMTP ready")
        mail_from = None
        rcpts = []  # [(address, behavior)]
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
                self._reply("250 OK")
            elif cmd == "RCPT":
                addr = _extract_addr(line)
                behavior = behavior_for(addr)
                if behavior == "tempfail":
                    self._reply("450 Mailbox temporarily unavailable, try later")
                elif behavior == "permfail":
                    self._reply("550 Mailbox unavailable, rejected")
                else:
                    rcpts.append((addr, behavior))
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
                drop = any(b in ("drop_after_data", "drop_silent") for _, b in rcpts)
                for addr, behavior in rcpts:
                    if behavior == "drop_silent":
                        continue  # 模拟崩溃：正文到手但没落账
                    log_received(addr, mail_from, body, behavior,
                                 0 if behavior == "drop_after_data" else 1)
                if drop:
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


class ThreadedSMTPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def start_receiver(host, port):
    server = ThreadedSMTPServer((host, port), SMTPHandler)
    thread = threading.Thread(target=server.serve_forever,
                              kwargs={"poll_interval": 0.5}, daemon=True)
    thread.start()
    return server
