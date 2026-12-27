"""Private order state. An explicit admin delivery is the payment decision."""

from __future__ import annotations

import contextlib
import re
import sqlite3
import time
import unicodedata

import market
import order_chat
from order_config import catalog, image_bytes, link, private_dir, private_file, yuan
import support_alert

QQ = re.compile(r"[1-9][0-9]{4,10}")
SAFE_CODE = re.compile(r"[^<>\[\]\s\x00-\x1f\x7f]{3,256}")
ADMIN_CMD = re.compile(r"^/?(?:发卡|卡密|确认到账并发货|待处理订单|允许重发|确认已送达)")
PRIVATE_TEXT = re.compile(
    r"【已核款[,，]订单|本单入口[:：]|"
    r"(?:卡密|兑换码|激活码|验证码|密码|cdk|token)(?:(?:是|为|[:=])\S|[a-z0-9_.+/=-]{3,})",
    re.I,
)


def sensitive(text):
    compact = re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))
    return bool(ADMIN_CMD.match(compact) or PRIVATE_TEXT.search(compact))


ADMIN_HELP = (
    "核实到账后，发「发卡 订单号 实际卡密」，可在末尾附本单的 HTTPS 链接。"
    "也可引用最初的订单通知回复卡密。\n查询可用「待处理订单」「查订单 订单号」「调价帮助」。"
)
BUYER_CMD = re.compile(
    r"(查订单|订单|我的订单|订单状态|订单查询|取消订单|已付款|我已付款|已支付|补发收款码)([0-9]{0,15})"
)
STATES = {
    "notice": "正在通知店主",
    "notice_failed": "通知未完成，请勿付款",
    "qr": "正在发送收款码",
    "qr_failed": "收款码发送结果待核实",
    "waiting": "等待付款或店主核款",
    "paid": "已提醒店主核款",
    "sending": "正在发卡，需核对发送结果",
    "unknown": "发卡结果待人工核对",
    "sent": "已发卡",
    "cancelled": "已取消",
}
SCHEMA = (
    """
CREATE TABLE IF NOT EXISTS drafts(
 buyer TEXT PRIMARY KEY, sku TEXT, title TEXT, amount TEXT, method TEXT, updated INTEGER);
CREATE TABLE IF NOT EXISTS orders(
 id INTEGER PRIMARY KEY, buyer TEXT NOT NULL, nickname TEXT NOT NULL,
 sku TEXT NOT NULL, item TEXT NOT NULL, amount TEXT NOT NULL, method TEXT NOT NULL,
 admin TEXT NOT NULL, status TEXT NOT NULL, notified_id TEXT, created INTEGER, updated INTEGER);
CREATE INDEX IF NOT EXISTS buyer_id ON orders(buyer,id);
CREATE UNIQUE INDEX IF NOT EXISTS active_item ON orders(buyer,sku)
 WHERE status NOT IN ('sent','cancelled');
CREATE TABLE IF NOT EXISTS receipts(
 sender TEXT, msg TEXT, created INTEGER, PRIMARY KEY(sender,msg));
"""
    + support_alert.SCHEMA
    + market.SCHEMA
)


def clean(value):
    return (
        "".join(
            c
            for c in str(value or "")
            if not unicodedata.category(c).startswith("C") and c not in "[]<>\u2028\u2029"
        ).strip()[:40]
        or "未提供"
    )


def number(n):
    return f"{int(n):03d}"


def summary(row):
    return f"订单 {number(row['id'])}  {row['item']}  {row['amount']} 元  {row['method']}"


def notice(row):
    no = number(row["id"])
    return (
        f"【新订单，请核实到账】\n买家账号 {row['buyer']}\n昵称 {row['nickname']}\n"
        f"订单号 {no}\n商品 {row['item']}\n价格 {row['amount']} 元\n付款方式 {row['method']}\n"
        f"买家确认了订单。请先核实到账，再发「发卡 {no} 实际卡密」或引用本条回复卡密。"
    )


@contextlib.contextmanager
def connection(cfg):
    root = private_dir(cfg)
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,60}", cfg["bot_uuid"]) or not QQ.fullmatch(str(cfg["bot_qq"])):
        raise ValueError("Invalid bot identity")
    path = private_file(root, f"orders-{cfg['bot_uuid']}-{cfg['bot_qq']}.sqlite3")
    with contextlib.closing(sqlite3.connect(path, timeout=3)) as db:
        db.row_factory = sqlite3.Row
        db.executescript(SCHEMA)
        yield db


class Desk:
    def __init__(self, cfg, db, send, uid, nick):
        self.cfg, self.db, self.send, self.uid = cfg, db, send, uid
        self.nick = clean(nick)
        self.admin = str(cfg["admin_qq"])
        products, self.methods, self.images = catalog(cfg)
        self.items = {p.key: p for p in products}
        self.now = int(time.time())

    def one(self, sql, *args):
        return self.db.execute(sql, args).fetchone()

    async def reply(self, message):
        await self.send(self.uid, message)

    def price(self, product):
        return yuan(market.sale(self.db, self.cfg, product))

    def menu(self, choices=()):
        lines = [
            f"{i}. {p.title}  {self.price(p)} 元"
            for i, p in enumerate(self.items.values(), 1)
            if not choices or p.key in choices
        ]
        title = "请选择具体商品" if choices else "商品列表"
        return (
            f"【{title}】\n"
            + "\n".join(lines)
            + "\n回复商品编号或名称。支持"
            + "、".join(self.methods)
            + "。"
        )

    def draft(self, product=None, method=""):
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO drafts VALUES(?,?,?,?,?,?)",
                (
                    self.uid,
                    product.key if product else "",
                    product.title if product else "",
                    self.price(product) if product else "",
                    method,
                    self.now,
                ),
            )

    def quote(self, product, method, detail=""):
        lines = [f"{product.title}，{self.price(product)} 元。"]
        if detail == "warranty":
            lines.append(product.warranty or "具体售后范围请先联系店主确认。")
        elif product.terms:
            lines.append(product.terms)
        elif detail == "terms":
            lines.append("具体购买要求请先联系店主确认。")
        if method:
            lines.append(f"已选{method}，核对无误后请回复「确认订单」。")
        else:
            lines.append("准备购买时请选择" + "或".join(self.methods) + "。")
        return "\n".join(lines)

    def latest(self, num, admin=False):
        filt, args = ("admin=?", [self.admin]) if admin else ("buyer=?", [self.uid])
        if num:
            filt += " AND id=?"
            args.append(int(num))
        return self.one("SELECT * FROM orders WHERE " + filt + " ORDER BY id DESC LIMIT 1", *args)

    def transition(self, oid, old, new, message_id=None):
        with self.db:
            return (
                self.db.execute(
                    "UPDATE orders SET status=?,updated=?,notified_id=coalesce(?,notified_id) WHERE id=? AND status=?",
                    (new, int(time.time()), message_id, oid, old),
                ).rowcount
                == 1
            )

    def current(self, row):
        if not row or not row["sku"]:
            return None
        product = self.items.get(row["sku"])
        if product and product.title == row["title"] and row["amount"] == self.price(product):
            return product
        return None

    async def handle(self, message_id, text, quote_id=None):
        """Return True only when the event must not go to the normal chat pipeline."""
        text = text.strip()
        key = re.sub(r"[\s，,。！!：:]+", "", text)
        if not message_id or str(message_id) in ("-1", "None") or len(str(message_id)) > 128:
            return True
        if market.CONTROL.match(text) or self.uid == self.admin:
            if not self._claim(message_id):
                return True
            if market.CONTROL.match(text):
                await market.manage(self, text, quote_id)
            else:
                await self.manage(text, quote_id)
            return True
        contains_secret = sensitive(text)
        private = contains_secret or quote_id is not None
        if category := support_alert.reason(text):
            await support_alert.notify(self, text, category, STATES)
            if private:
                await self.reply("售后请提供订单号和打码后的报错，请勿发送完整卡密。")
            return private
        if ADMIN_CMD.match(key):
            await self.reply("仅限管理员私聊。请勿发送完整卡密。")
            return True
        if contains_secret:
            await self.reply("请勿发送卡密或其他凭据。需要帮助可发「转人工」并附订单号。")
            return True
        if not text or len(text) > 400:
            return private
        draft = self.one("SELECT * FROM drafts WHERE buyer=? AND updated>=?", self.uid, self.now - 1800)
        cmd = BUYER_CMD.fullmatch(key)
        current = self.current(draft)
        if not cmd and key.isdecimal() and not re.fullmatch(r"[1-9][0-9]?", key):
            await self.reply("请按「价格表」中的编号选择商品，查询订单请发「查订单 订单号」。")
            return True
        turn = order_chat.interpret(
            text, list(self.items.values()), self.methods, current.key if current else ""
        )
        if not cmd and turn.kind == "other":
            if private:
                await self.reply("为保护隐私，请取消引用后重新提问，勿发送完整卡密。")
            return private
        if not self._claim(message_id):
            return True
        if cmd:
            await self.buyer_action(*cmd.groups())
        elif turn.kind == "paid":
            await self.buyer_action("已付款", "")
        elif turn.kind == "cancel":
            with self.db:
                self.db.execute("DELETE FROM drafts WHERE buyer=?", (self.uid,))
            await self.reply("已清除待确认选择。已建订单请用「取消订单 订单号」。")
        elif turn.kind == "ambiguous":
            self.draft()
            await self.reply(self.menu(turn.choices))
        elif draft and (
            (draft["sku"] and not current) or (draft["method"] and draft["method"] not in self.methods)
        ):
            self.draft()
            await self.reply("报价或配置已变更，请重新选择。\n" + self.menu())
        elif turn.kind == "menu":
            if not draft:
                self.draft()
            await self.reply(
                self.menu() + (("\n" + self.quote(current, draft["method"])) if current else "")
            )
        elif turn.kind == "hold":
            self.draft(current)
            await self.reply("先不发码。准备好时可重新选择付款方式。")
        elif turn.kind == "confirm":
            if current and draft["method"]:
                await self.create(draft)
            elif current:
                await self.reply(self.quote(current, ""))
            else:
                last = self.latest("")
                if last and not draft:
                    await self.reply(self.status(last))
                else:
                    await self.reply("请先确定商品和付款方式。\n" + self.menu())
        else:
            product = self.items.get(turn.item) or current
            previous = draft["method"] if draft and (not current or current == product) else ""
            method = turn.method or previous
            if turn.kind == "payment_choice":
                method = ""
            if turn.kind in ("price", "terms", "warranty", "help") and product != current:
                method = ""
            self.draft(product, method)
            answer = self.quote(product, method, turn.kind) if product else self.menu()
            if turn.kind == "payment_choice":
                answer = "请只选一种付款方式。\n" + answer
            await self.reply(answer)
        return True

    def _claim(self, message_id):
        with self.db:
            if not self.db.execute(
                "INSERT OR IGNORE INTO receipts VALUES(?,?,?)", (self.uid, str(message_id), self.now)
            ).rowcount:
                return False
            self.db.execute("DELETE FROM drafts WHERE updated<?", (self.now - 1800,))
            self.db.execute("DELETE FROM receipts WHERE created<?", (self.now - 7 * 86400,))
            self.db.execute(
                "UPDATE orders SET status='notice_failed' WHERE status='notice' AND updated<?",
                (self.now - 180,),
            )
            self.db.execute(
                "UPDATE orders SET status='qr_failed' WHERE status='qr' AND updated<?", (self.now - 180,)
            )
        return True

    @staticmethod
    def status(row):
        result = f"{summary(row)}\n状态：{STATES[row['status']]}"
        if row["status"] == "notice_failed":
            result += "\n如需重试，请重新选择原商品和付款方式，再确认订单。"
        if row["status"] in ("waiting", "qr_failed"):
            result += f"\n未收到图片可发「补发收款码 {number(row['id'])}」。已付请勿重复付款。"
        return result

    async def create(self, draft):
        try:
            image_bytes(self.images[draft["method"]])
        except (OSError, ValueError, KeyError):
            return await self.reply("暂时无法读取该收款图片，请换一种方式或联系管理员。")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.one("SELECT * FROM drafts WHERE buyer=?", self.uid) != draft or not self.current(
                draft
            ):
                self.db.commit()
                return await self.reply("报价或选择已变更，请重新选择商品。")
            cur = self.db.execute(
                """INSERT OR IGNORE INTO orders(buyer,nickname,sku,item,amount,method,admin,status,created,updated)
                   SELECT buyer,?,sku,title,amount,method,?,'notice',?,? FROM drafts
                   WHERE buyer=? AND sku=? AND title=? AND amount=? AND method=? AND updated=?""",
                (
                    self.nick,
                    self.admin,
                    self.now,
                    self.now,
                    self.uid,
                    draft["sku"],
                    draft["title"],
                    draft["amount"],
                    draft["method"],
                    draft["updated"],
                ),
            )
            created = cur.rowcount == 1
            row = self.one(
                "SELECT * FROM orders WHERE buyer=? AND sku=? AND status NOT IN ('cancelled','sent')",
                self.uid,
                draft["sku"],
            )
            retry = not created and row and row["status"] == "notice_failed"
            matches = retry and (row["item"], row["amount"], row["method"], row["admin"]) == (
                draft["title"],
                draft["amount"],
                draft["method"],
                self.admin,
            )
            if not retry or matches:
                self.db.execute(
                    """DELETE FROM drafts WHERE buyer=? AND sku=? AND title=? AND amount=?
                                   AND method=? AND updated=?""",
                    (
                        self.uid,
                        draft["sku"],
                        draft["title"],
                        draft["amount"],
                        draft["method"],
                        draft["updated"],
                    ),
                )
        if not created:
            if retry and not matches:
                return await self.reply(
                    f"原订单与本次确认内容不同，未发收款码。请先发「取消订单 {number(row['id'])}」"
                    "取消原单，再重新选择。"
                )
            if matches:
                return await self.checkout(row)
            return await self.reply(
                "已有同一商品的订单，请勿重复付款。\n" + self.status(row) if row else "请重新选择商品。"
            )
        await self.checkout(row)

    async def checkout(self, row, resend=False):
        oid, old = row["id"], row["status"]
        if row["admin"] != self.admin:
            return await self.reply("订单管理员已经变更，请联系店主。")
        if resend:
            if old not in ("waiting", "qr_failed") or not self.transition(oid, old, "qr"):
                return await self.reply("当前状态不能补发收款码。")
        else:
            if old == "notice_failed" and not self.transition(oid, old, "notice"):
                return
            try:
                mid = await self.send(self.admin, notice(row))
            except Exception:
                if self.transition(oid, "notice", "notice_failed"):
                    # Retain the exact selection for retry, without replacing a newer choice.
                    with self.db:
                        self.db.execute(
                            "INSERT OR IGNORE INTO drafts VALUES(?,?,?,?,?,?)",
                            (self.uid, row["sku"], row["item"], row["amount"], row["method"], self.now),
                        )
                return await self.reply(
                    f"订单 {number(oid)} 暂时无法通知店主，请勿付款。稍后回复「确认订单」重试。"
                )
            if not self.transition(oid, "notice", "qr", str(mid) if mid is not None else None):
                return
        try:
            data = image_bytes(self.images[row["method"]])
            msg = (
                f"【{row['method']}收款码】\n{summary(row)}\n"
                f"请核对金额，仅付一次，备注订单号 {number(oid)}。"
                f"付款后可回复「已付款 {number(oid)}」，等待店主核实。"
            )
            await self.send(row["buyer"], msg, data)
        except Exception:
            self.transition(oid, "qr", "qr_failed")
            with contextlib.suppress(Exception):
                await self.send(self.admin, f"{summary(row)}\n收款码发送结果不明，请联系买家核对。")
            return await self.reply(
                f"收款码发送结果不明。未收到可发「补发收款码 {number(oid)}」，已付请勿重付。"
            )
        self.transition(oid, "qr", "waiting")

    async def buyer_action(self, cmd, num):
        if cmd == "取消订单" and not num:
            with self.db:
                removed = self.db.execute("DELETE FROM drafts WHERE buyer=?", (self.uid,)).rowcount
            if removed:
                return await self.reply("已取消本次选择。")
        if not num and cmd in ("取消订单", "已付款", "我已付款", "已支付", "补发收款码"):
            rows = self.db.execute(
                "SELECT * FROM orders WHERE buyer=? AND status NOT IN ('cancelled','sent') ORDER BY id DESC LIMIT 6",
                (self.uid,),
            ).fetchall()
            if len(rows) > 1:
                return await self.reply(
                    f"请指定订单号，例如「{cmd} {number(rows[0]['id'])}」。\n"
                    + "\n".join(summary(r) for r in rows)
                )
            row = rows[0] if rows else None
        else:
            row = self.latest(num)
        if not row:
            return await self.reply("没有找到你的订单。发送「下单」查看套餐。")
        oid, old = row["id"], row["status"]
        if cmd == "补发收款码":
            return await self.checkout(row, resend=True)
        if cmd == "取消订单" and old in ("waiting", "notice_failed", "qr_failed"):
            if self.transition(oid, old, "cancelled"):
                if old != "notice_failed":
                    with contextlib.suppress(Exception):
                        await self.send(row["admin"], summary(row) + "\n买家已取消，请勿发卡。")
                return await self.reply("已取消订单 " + number(oid) + "。如已付款，请联系店主核对。")
        if cmd in ("已付款", "我已付款", "已支付") and old in ("waiting", "qr_failed"):
            if self.transition(oid, old, "paid"):
                try:
                    await self.send(
                        row["admin"],
                        summary(row) + f"\nQQ号：{self.uid}\n买家自报已付，请先核实实际到账。",
                    )
                except Exception:
                    self.transition(oid, "paid", old)
                    return await self.reply("提醒店主失败，请稍后重试。请勿重复付款。")
                return await self.reply(f"已提醒店主核对订单 {number(oid)}，请勿重复付款。")
        await self.reply(self.status(self.latest(str(oid))))

    async def manage(self, text, quote_id):
        if text in ("待处理", "待处理订单", "订单列表"):
            rows = self.db.execute(
                "SELECT * FROM orders WHERE admin=? AND status NOT IN ('sent','cancelled') ORDER BY id DESC LIMIT 15",
                (self.admin,),
            ).fetchall()
            return await self.reply(
                "\n".join(summary(r) + " " + STATES[r["status"]] for r in rows) or "暂无待处理订单。"
            )
        if m := re.fullmatch(r"(查订单|确认已送达|允许重发)\s*([0-9]{1,15})", text):
            cmd, num = m.groups()
            row = self.latest(num, True)
            if not row:
                return await self.reply("未找到订单。")
            if cmd == "查订单":
                return await self.reply(
                    self.status(row) + f"\nQQ号：{row['buyer']}\nQQ昵称：{row['nickname']}"
                )
            if row["status"] == "unknown" or (
                row["status"] == "sending" and self.now - row["updated"] > 180
            ):
                new = "sent" if cmd == "确认已送达" else "paid"
                if self.transition(row["id"], row["status"], new):
                    return await self.reply(
                        "已登记送达。" if new == "sent" else "已允许重新发卡，请先核实未送达后再发。"
                    )
            return await self.reply("订单状态不允许此操作。")
        match = re.fullmatch(
            r"(?:发卡|卡密|确认到账并发货)\s*([0-9]{1,15})[\s：:]+(\S+)(?:\s+(.{1,1200}))?", text, re.S
        )
        attachment = ""
        if quote_id is not None:
            rows = self.db.execute(
                "SELECT * FROM orders WHERE admin=? AND notified_id=?", (self.admin, str(quote_id))
            ).fetchall()
            if len(rows) != 1 or match and int(match[1]) != rows[0]["id"]:
                return await self.reply("引用与订单不匹配。请取消引用后按订单号发卡。")
            row = rows[0]
            if match:
                code, attachment = match[2], match[3] or ""
            else:
                bare = re.sub(r"^(?:发卡|卡密)[\s:：]+", "", text)
                parts = bare.split(None, 1)
                if not parts or not re.fullmatch(r"[A-Za-z0-9_.=/+\-]{6,256}", parts[0]):
                    return await self.reply(ADMIN_HELP)
                code = parts[0]
                attachment = parts[1] if len(parts) > 1 else ""
        elif match:
            row = self.latest(match[1], True)
            code, attachment = match[2], match[3] or ""
        else:
            return await self.reply(ADMIN_HELP)
        if not row:
            return await self.reply("未找到订单。")
        if (
            not SAFE_CODE.fullmatch(code)
            or code in {"卡密内容", "实际卡密", "卡密", "你的卡密"}
            or "://" in code
        ):
            return await self.reply("请核对卡密格式。" + ADMIN_HELP)
        product = self.items.get(row["sku"])
        if not product or product.title != row["item"]:
            return await self.reply("商品配置已变更，未发送。请检查原订单。")
        try:
            url = link(attachment) if attachment else product.url
        except ValueError:
            return await self.reply("未发送。附加内容只支持本单的 HTTPS 网址。")
        oid, old = row["id"], row["status"]
        no = number(oid)
        if old not in ("waiting", "paid", "qr_failed") or not self.transition(oid, old, "sending"):
            return await self.reply(f"订单 {no} 当前为「{STATES[old]}」，未再次发卡。")
        lines = [f"【已核款，订单 {no}】", product.title, "卡密：" + code]
        if url:
            lines.append("本单入口：" + url)
        if product.delivery:
            lines.append(product.delivery)
        lines.append(f"请妥善保管卡密，仅在需要售后时提供订单号 {no}。")
        try:
            await self.send(row["buyer"], "\n".join(lines))
        except Exception:
            self.transition(oid, "sending", "unknown")
            return await self.reply(
                f"订单 {no} 发送结果不明，已锁定。核对聊天后，已送达请发「确认已送达 {no}」，"
                f"确认未送达请发「允许重发 {no}」再发卡。"
            )
        self.transition(oid, "sending", "sent")
        await self.reply(f"订单 {no} 已提交发卡，勿重复发送。")
