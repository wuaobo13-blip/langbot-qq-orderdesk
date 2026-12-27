"""Private store-owner reminders. Never relay messages or change order state."""

import logging
import re
import unicodedata

COOLDOWN = 300
SCHEMA = """
CREATE TABLE IF NOT EXISTS support_alerts(
 admin TEXT NOT NULL, buyer TEXT NOT NULL, started INTEGER NOT NULL,
 delivered INTEGER NOT NULL, PRIMARY KEY(admin,buyer));
"""

# Match requests, not every mention of customer support or a warranty.
PERSON = r"(?:人工(?:客服|服务|售后|人员)?|真人(?:客服)?|(?:在线)?客服(?:人员)?|老板|店主|店长|管理员)"
ACTION = (
    r"(?:转(?:接|到|给)?|接通|接|安排|联[系络]|呼叫|叫|喊|找|换|让|请|求|需要|想要|我要|给我来|来)"
    r"(?:个|下|一下|一个|一位|位|到|给|个能说话的)?(?:你们的?|你家)?"
)
REQUEST = re.compile(
    ACTION
    + PERSON
    + r"|"
    + PERSON
    + r"(?:在不在|在[吗嘛么不呀啊哪]|在线吗|呢$|出来|回一下|来一下|帮我|处理一下|接一下|能来|可以帮)|"
    r"(?:有没有|有|能不能|可以|麻烦|要|想|请问有|帮我)(?:个|一个|一位)?(?:真人|人工|在线客服|客服)(?:客服|服务|售后)?(?:吗|嘛|么|啊|呀|呢|不$|在线|帮忙|处理|解决|回复|介入|接待|$)|"
    r"(?:找|联系|叫|需要|转|我要)(?:一下|个)?售后(?:客服|人员|处理|帮忙|吗|$)|^售后$|"
    r"(?:跟|和|与)" + PERSON + r"(?:说话|沟通|聊聊|对话|聊|谈)|不想(?:跟|和|与)机器人(?:聊|说话|沟通)|"
    r"^(?:请问|你好|喂|在吗|麻烦|麻烦来个|帮忙|呼叫|求|找|转|要)?"
    + PERSON
    + r"(?:吗|呀|啊|吧|在|在吗|在线|谢谢|一下|接待|帮忙|帮忙处理|出来一下|客服|人工)*$"
)
DECLINE = re.compile(
    r"(?:不想|不必|别|不用|无需|不需要|不要|不想要|先不|暂时不|取消|没必要|不麻烦|不找|不转|不叫|不联系|不是要|不让|没有必要|没说要)"
    r"(?:再|你|给我|帮我|麻烦|去|请|叫|找|联系|转|接|了|让|一个|个|一下|什么){0,5}(?:人工|真人|老板|客服|店主|店长|售后)|"
    r"(?:人工|真人|客服|老板|店主)(?:就)?(?:不用了|不需要了|先别|不用找了)"
)
QUESTION = re.compile(
    r"你是(?:不是)?(?:人工|真人|客服|店主|老板)|(?:人工|真人)(?:客服)?(?:收费|价格|费用|几点|工作时间|上班时间|下班时间|还是机器人|有什么用)|"
    r"(?:如果|假如|万一|要是|到时候|以后|将来|将要|届时|下次).{0,40}(?:人工|真人|客服|老板|店主|售后)|"
    r"(?:人工|真人)(?:代充|充值|操作|发货|发卡|审核|核对|核款|到账|续费|智能|确认|支付|售卖)"
)
REFUND = re.compile(
    r"^(?:退款|退钱|退费)(?:吧|谢谢)?$|(?:我要|我想|我得|我申请|想要|要求|帮我|给我|麻烦|申请|能帮我|请求)"
    r"(?:办理|办|申请|一下)?(?:退款|退一下款|退钱|退费|退单)"
)
COMPLAINT = re.compile(r"^(?:投诉|要投诉|投诉客服|投诉订单)$|我要投诉|我想投诉|帮我投诉|投诉你")
CARD_PROBLEM = re.compile(
    r"(?:卡密|激活码|兑换码|cdk).{0,16}(?:用不了|无法使用|不能用|失效|无效|不对|报错|已被使用|已使用|兑换不了|无法兑换|错误|过期|激活不了)|"
    r"(?:无法使用|用不了|兑换不了|无效的)(?:卡密|兑换码|激活码)|(?:提示|显示)(?:已被使用|无效卡密)"
)
HYPOTHETICAL = re.compile(
    r"假如|万一|要是|如果|是否会|会不会|比如|举例|还没买|政策|规则|条件|能否|可以申请|能申请|如何申请|怎么申请|"
    r"(?:不想要?|不需要|不|不用|不要|取消|别|撤销)(?:申请|帮我|给我)?(?:退|投诉)|不申请|不是要|没说要|不是我"
)
ORDER_ID = re.compile(r"(?:订单(?:编号|号)?|单号)\s*[：:#]?\s*([0-9]{1,15})(?![0-9])")


def reason(text):
    key = re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", text[:1500])).lower()
    if (
        not key
        or DECLINE.search(key)
        or key.startswith(("发卡", "确认到账并发货", "确认已送达", "允许重发"))
    ):
        return ""
    if not HYPOTHETICAL.search(key):
        if COMPLAINT.search(key):
            return "买家要求投诉"
        if REFUND.search(key):
            return "买家申请退款"
        if CARD_PROBLEM.search(key):
            return "买家反馈卡密或兑换异常"
    if REQUEST.search(key) and not QUESTION.search(key):
        return "买家请求人工客服"
    return ""


def notice(d, text, category, states):
    # Only assemble fixed fields. No buyer-supplied message, history, or image is copied.
    result = f"【人工客服提醒】\nQQ号：{d.uid}\nQQ昵称：{d.nick}\n原因：{category}"
    numbers = set(ORDER_ID.findall(unicodedata.normalize("NFKC", text[:1500])))
    sql = "SELECT * FROM orders WHERE buyer=? AND admin=?"
    if numbers:
        order = (
            d.one(sql + " AND id=?", d.uid, d.admin, int(next(iter(numbers))))
            if len(numbers) == 1
            else None
        )
        label = "相关订单"
    else:
        order = d.one(sql + " ORDER BY id DESC LIMIT 1", d.uid, d.admin)
        label = "最近订单"
    if order:
        result += (
            f"\n{label}：{order['id']:03d}  {order['item']}  {order['amount']} 元"
            f"\n订单状态：{states.get(order['status'],'请查订单')}"
        )
    return result


async def notify(d, text, category, states):
    if d.uid == d.admin or not category:
        return
    # Reserve before awaiting OneBot so simultaneous requests generate one reminder.
    with d.db:
        d.db.execute("DELETE FROM support_alerts WHERE started<=?", (d.now - COOLDOWN,))
        claimed = d.db.execute(
            """INSERT INTO support_alerts(admin,buyer,started,delivered)
            VALUES(?,?,?,0) ON CONFLICT(admin,buyer) DO UPDATE SET started=excluded.started,delivered=0
            WHERE delivered=0 AND started<=?""",
            (d.admin, d.uid, d.now, d.now - 60),
        ).rowcount
    if not claimed:
        return
    args = (d.admin, d.uid, d.now)
    try:
        await d.send(d.admin, notice(d, text, category, states))
    except Exception:
        with d.db:
            d.db.execute("DELETE FROM support_alerts WHERE admin=? AND buyer=? AND started=?", args)
        logging.getLogger(__name__).warning("OneBot support reminder not acknowledged")
    else:
        with d.db:
            d.db.execute(
                "UPDATE support_alerts SET delivered=1 WHERE admin=? AND buyer=? AND started=?", args
            )
