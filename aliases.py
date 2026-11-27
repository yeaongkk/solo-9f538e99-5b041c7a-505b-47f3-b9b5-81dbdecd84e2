"""别名/组展开。

SMTP 收信端在 **每次 RCPT TO 获准时** 调用这里确定实际收件邮箱；网页“试查”
也走同一个入口。展开只沿本组可达的成员关系走，同一个组的成员关系在一次展开中
最多读一次（环用路径检测，重复引用用结果缓存）。

成员语法（收信页编辑框，每行一个）：
- ``alice@lab.local``        实际邮箱
- ``@team@lab.local``        引用另一个别名/组（@ 前缀）

保存时先完整校验（空组 / 找不到被引用的组 / 成环 / 邮箱与组地址冲突），
任一项不通过就整体拒绝，库里原设置保持不变。
"""
from contextlib import contextmanager

KINDS = ("alias", "group")
KIND_LABELS = {"alias": "别名", "group": "组"}


def normalize(address):
    """比较用的归一化：去空白、转小写。"""
    return (address or "").strip().lower()


def _display(address):
    return (address or "").strip()


class GroupError(Exception):
    def __init__(self, message):
        super().__init__(message)
        self.message = message


class ExpansionError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


@contextmanager
def _read_snapshot(conn):
    """WAL 下的只读快照：展开期间看到的别名配置保持一致，且不阻塞改组提交。"""
    started = not conn.in_transaction
    if started:
        conn.execute("BEGIN")
    try:
        yield
    finally:
        if started:
            conn.rollback()


def _load_from_db(conn, addr_norm):
    """读一个组的显示地址和成员关系；不是组返回 None。

    每个组只查一次成员表；成员顺序按 position/id。
    """
    row = conn.execute(
        "SELECT id, address FROM mail_groups WHERE address=?",
        (addr_norm,)).fetchone()
    if row is None:
        return None
    members = conn.execute(
        "SELECT member, is_group FROM group_members"
        " WHERE group_id=? ORDER BY position, id", (row["id"],)).fetchall()
    return (row["address"],
            [(m["member"], bool(m["is_group"])) for m in members])


def _walk(load_members, root_norm):
    """沿 root 可达的组遍历，返回各邮箱（保序、去重）与实际读取的成员关系。

    load_members(addr_norm) -> (display, [(member_display, is_group)]) | None
    每条成员关系在一次展开中最多读一次；环用当前路径检测（重复引用会命中
    已完成的缓存，不重读成员表）。
    """
    relations = []
    groups_read = []
    cache = {}   # 已完成的组 -> 邮箱列表
    path = []
    path_set = set()

    def visit(addr_norm):
        if addr_norm in path_set:
            chain = " → ".join(path + [addr_norm])
            raise ExpansionError("cycle", "成员关系成环：%s" % chain)
        if addr_norm in cache:
            return cache[addr_norm]
        loaded = load_members(addr_norm)
        if loaded is None:
            raise ExpansionError("missing", "找不到被引用的组：%s" % addr_norm)
        display, members = loaded
        groups_read.append(display)
        if not members:
            raise ExpansionError("empty", "空组：%s" % display)
        path.append(display)
        path_set.add(addr_norm)
        out = []
        try:
            for member_display, is_group in members:
                relations.append({
                    "group": display,
                    "member": member_display,
                    "is_group": is_group,
                })
                if is_group:
                    out.extend(visit(normalize(member_display)))
                else:
                    out.append(member_display)
        finally:
            path.pop()
            path_set.discard(addr_norm)
        cache[addr_norm] = out
        return out

    try:
        raw_mailboxes = visit(root_norm)
    except ExpansionError as e:
        return {
            "status": e.status,
            "error": e.message,
            "mailboxes": [],
            "relations": relations,
            "groups": groups_read,
        }

    mailboxes, seen = [], set()
    for mb in raw_mailboxes:
        key = normalize(mb)
        if not key or key in seen:
            continue
        seen.add(key)
        mailboxes.append(_display(mb))
    if not mailboxes:
        return {
            "status": "empty",
            "error": "该组展开后没有实际邮箱",
            "mailboxes": [],
            "relations": relations,
            "groups": groups_read,
        }
    return {
        "status": "ok",
        "error": None,
        "mailboxes": mailboxes,
        "relations": relations,
        "groups": groups_read,
    }


def expand_address(conn, address):
    """SMTP 与网页试查共用的展开入口。

    地址本身不是别名/组时按直投邮箱处理（一条）。返回字典：
    input / kind / status / error / mailboxes / relations / groups。
    """
    addr_norm = normalize(address)
    with _read_snapshot(conn):
        root = _load_from_db(conn, addr_norm)
        if root is None:
            return {
                "input": _display(address),
                "kind": "mailbox",
                "status": "not_found",
                "error": "找不到这个别名/组；SMTP 按直投邮箱处理",
                "mailboxes": [_display(address)],
                "relations": [],
                "groups": [],
            }
        loaded = {addr_norm: root}  # 根组只读一次

        def load(addr):
            if addr not in loaded:
                loaded[addr] = _load_from_db(conn, addr)
            return loaded[addr]

        result = _walk(load, addr_norm)
    result.update({"input": _display(address), "kind": "group"})
    return result


def parse_member_lines(raw):
    """把编辑框内容拆成 [(member, is_group)]，保持顺序、去重。"""
    members, seen = [], set()
    for line in (raw or "").replace(",", "\n").splitlines():
        text = line.strip()
        if not text:
            continue
        is_group = text.startswith("@")
        member = text[1:].strip() if is_group else text
        key = normalize(member)
        if not key or (key, is_group) in seen:
            continue
        seen.add((key, is_group))
        members.append((member, is_group))
    return members


def format_member_lines(members):
    return "\n".join(("@" if is_group else "") + member
                     for member, is_group in members)


def _proposed_loader(conn, root_norm, root_display, proposed_members):
    """校验时：被编辑的组用提交上来的成员，其余引用照库里现状读。"""
    db_cache = {}

    def load(addr_norm):
        if addr_norm == root_norm:
            return (root_display, proposed_members)
        if addr_norm not in db_cache:
            db_cache[addr_norm] = _load_from_db(conn, addr_norm)
        return db_cache[addr_norm]

    return load


def save_group(conn, address, kind, raw_members):
    """新建或改组（地址是标识，编辑时不变）。

    只动这一行组和它的成员关系；校验只沿本组可达的引用走。
    任何校验失败抛 GroupError，调用方回滚，原设置不变。
    """
    addr_display = _display(address)
    addr_norm = normalize(addr_display)
    if not addr_norm:
        raise GroupError("组地址不能为空")
    if kind not in KINDS:
        raise GroupError("类型只能是别名或组")
    members = parse_member_lines(raw_members)
    if not members:
        raise GroupError("空组：至少填写一个成员，原设置保持不变")

    existing = conn.execute(
        "SELECT id FROM mail_groups WHERE address=?", (addr_norm,)).fetchone()
    group_id = existing["id"] if existing else None

    # 逐条成员做校验所需的引用查询（不扫描全表）
    for member, is_group in members:
        m_norm = normalize(member)
        if not is_group and m_norm == addr_norm:
            raise GroupError(
                "成员 %s 与组自身地址相同；请改写为实际邮箱，原设置保持不变"
                % member)
        if is_group and m_norm == addr_norm:
            raise GroupError("成员关系成环：%s → %s，原设置保持不变"
                             % (addr_display, member))
        row = conn.execute(
            "SELECT address FROM mail_groups WHERE address=?", (m_norm,)
        ).fetchone()
        if is_group:
            if row is None:
                raise GroupError("找不到被引用的组：%s" % member)
        elif row is not None:
            raise GroupError(
                "成员 %s 是已存在的组；引用其他组请写成 @%s" % (member, member))

    # 新组地址若已被别的组当作普通邮箱成员，会造成同一地址两种解释，拒绝
    clash = conn.execute(
        "SELECT g.address FROM group_members m"
        " JOIN mail_groups g ON g.id = m.group_id"
        " WHERE m.is_group=0 AND m.member=? AND g.address<>? LIMIT 1",
        (addr_norm, addr_norm)).fetchone()
    if clash is not None:
        raise GroupError(
            "地址 %s 已作为普通邮箱出现在组 %s 的成员里，不能同时建组；"
            "原设置保持不变" % (addr_display, clash["address"]))

    # 用提交后的成员做一次完整可达性校验：空组 / 缺失引用 / 成环
    result = _walk(
        _proposed_loader(conn, addr_norm, addr_display, members), addr_norm)
    if result["status"] != "ok":
        raise GroupError("校验未通过（%s），原设置保持不变"
                         % result["error"])

    if group_id is None:
        cur = conn.execute(
            "INSERT INTO mail_groups (address, kind) VALUES (?,?)",
            (addr_display, kind))
        group_id = cur.lastrowid
    else:
        conn.execute(
            "UPDATE mail_groups SET kind=?,"
            " updated_at=datetime('now','localtime') WHERE id=?",
            (kind, group_id))
        conn.execute("DELETE FROM group_members WHERE group_id=?", (group_id,))
    for position, (member, is_group) in enumerate(members):
        conn.execute(
            "INSERT INTO group_members (group_id, member, is_group, position)"
            " VALUES (?,?,?,?)",
            (group_id, member, 1 if is_group else 0, position))
    return group_id


def load_group(conn, group_id):
    row = conn.execute(
        "SELECT * FROM mail_groups WHERE id=?", (group_id,)).fetchone()
    if row is None:
        return None, []
    members = conn.execute(
        "SELECT member, is_group FROM group_members"
        " WHERE group_id=? ORDER BY position, id", (group_id,)).fetchall()
    return row, [(m["member"], bool(m["is_group"])) for m in members]


def delete_group(conn, group_id):
    """仅当没有别的组引用它时可删；否则保留原设置。"""
    row = conn.execute(
        "SELECT * FROM mail_groups WHERE id=?", (group_id,)).fetchone()
    if row is None:
        raise GroupError("组不存在")
    ref = conn.execute(
        "SELECT g.address FROM group_members m"
        " JOIN mail_groups g ON g.id = m.group_id"
        " WHERE m.is_group=1 AND m.member=? AND m.group_id<>?"
        " LIMIT 1", (row["address"], group_id)).fetchone()
    if ref is not None:
        raise GroupError(
            "组 %s 仍被 %s 引用，先改组该引用；原设置保持不变"
            % (row["address"], ref["address"]))
    conn.execute("DELETE FROM mail_groups WHERE id=?", (group_id,))
