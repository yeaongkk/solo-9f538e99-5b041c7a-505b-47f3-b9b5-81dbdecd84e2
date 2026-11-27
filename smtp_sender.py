"""极简 SMTP 投递客户端：逐地址发送，精确区分
delivered(收到 250) / tempfail(4xx) / permfail(5xx) /
reply_lost(正文已发出但未收到 DATA 最终答复) / error(更早阶段的失败)。

返回 (result, copy_used, detail)：
- copy_used=True 表示正文已经送上线路（delivered / reply_lost / DATA 阶段被拒），
  要计入本轮正文份数——答复丢失照计一份。
"""
import socket

MAIL_FROM = "ops@drill.local"


def _read_reply(f):
    """读一行（或多行）SMTP 答复；连接被关闭返回 None。"""
    last = None
    while True:
        line = f.readline()
        if not line:
            return None
        text = line.decode("utf-8", "replace").rstrip("\r\n")
        last = text
        # 多行答复形如 "250-xxx"，末行是 "250 xxx"
        if len(text) >= 4 and text[3] == "-":
            continue
        return text


def _dot_stuff(body):
    text = body.replace("\r\n", "\n").replace("\r", "\n")
    out = []
    for line in text.split("\n"):
        if line.startswith("."):
            line = "." + line
        out.append(line)
    return "\r\n".join(out)


def send_one(host, port, address, body, timeout=8):
    try:
        sock = socket.create_connection((host, port), timeout=timeout)
    except OSError as e:
        return ("error", False, "连接失败: %s" % e)
    try:
        sock.settimeout(timeout)
        f = sock.makefile("rb")

        def cmd(c):
            sock.sendall(c.encode("utf-8") + b"\r\n")
            return _read_reply(f)

        greeting = _read_reply(f)
        if not greeting or not greeting.startswith("220"):
            return ("error", False, "问候异常: %s" % greeting)

        r = cmd("HELO drill-sender.local")
        if not r or not r.startswith("250"):
            return ("error", False, "HELO 被拒: %s" % r)

        r = cmd("MAIL FROM:<%s>" % MAIL_FROM)
        if not r or not r.startswith("250"):
            return ("error", False, "MAIL FROM 被拒: %s" % r)

        r = cmd("RCPT TO:<%s>" % address)
        code = r[:1] if r else ""
        if code == "4":
            return ("tempfail", False, r)
        if code == "5":
            return ("permfail", False, r)
        if not r or not r.startswith("250"):
            return ("error", False, "RCPT TO 异常: %s" % r)

        r = cmd("DATA")
        if r and r[:1] == "4":
            return ("tempfail", False, r)
        if r and r[:1] == "5":
            return ("permfail", False, r)
        if not r or not r.startswith("354"):
            return ("error", False, "DATA 被拒: %s" % r)

        # 正文送上线路：从此刻起无论结果如何都计一份正文
        payload = _dot_stuff(body) + "\r\n.\r\n"
        sock.sendall(payload.encode("utf-8"))
        try:
            r = _read_reply(f)
        except (ConnectionResetError, BrokenPipeError, socket.timeout, OSError) as e:
            return ("reply_lost", True, "DATA 后连接中断，未收到最终答复: %s" % e)
        if r is None:
            return ("reply_lost", True, "DATA 后连接被关闭，未收到最终答复")
        if r.startswith("250"):
            return ("delivered", True, r)
        if r[:1] == "4":
            return ("tempfail", True, "DATA 最终答复: %s" % r)
        if r[:1] == "5":
            return ("permfail", True, "DATA 最终答复: %s" % r)
        return ("error", True, "DATA 最终答复异常: %s" % r)
    except (ConnectionResetError, BrokenPipeError) as e:
        return ("error", False, "连接被重置: %s" % e)
    except socket.timeout as e:
        return ("error", False, "超时: %s" % e)
    except OSError as e:
        return ("error", False, "套接字错误: %s" % e)
    finally:
        try:
            sock.close()
        except Exception:
            pass
