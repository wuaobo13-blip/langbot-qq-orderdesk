"""Fictional products, no external services or credentials."""

import unittest
from types import SimpleNamespace

from order_chat import Turn, interpret


def make(key, title, *aliases):
    return SimpleNamespace(key=key, title=title, aliases=aliases)


CATALOG = [
    make("morning", "晨光月卡", "晨光", "月卡"),
    make("hills", "远山月卡", "远山", "月卡"),
    make("long", "远山月卡加长版", "加长版"),
    make("sample", "Sample A", "s.a"),
]
WAYS = {"方式甲": ("甲付",), "方式乙": ("乙付",)}


def parse(text, chosen=""):
    return interpret(text, CATALOG, WAYS, chosen)


class ChatTest(unittest.TestCase):
    def test_menu(self):
        for text in ("价格表", "下单", "商品列表", "你家有什么套餐？"):
            self.assertEqual(parse(text), Turn("menu"))
        for text in ("1", "第一个", "选一", "第１款", "我选第一个套餐"):
            self.assertEqual(parse(text), Turn("select", "morning"), text)
        self.assertEqual(parse("选第二个，方式乙"), Turn("select", "hills", "方式乙"))
        many = [make(str(i), f"样例{i}") for i in range(1, 24)]
        for text, key in (("十一", "11"), ("第十款", "10"), ("二十三", "23")):
            self.assertEqual(interpret(text, many, WAYS).item, key)

    def test_specific_and_ambiguous(self):
        self.assertEqual(parse("月卡"), Turn("ambiguous", choices=("morning", "hills")))
        self.assertEqual(parse("我要买月卡", "hills"), Turn("select", "hills"))
        self.assertEqual(parse("晨光还是远山", "morning").kind, "ambiguous")
        self.assertEqual(parse("我想开个远山月卡加长版"), Turn("select", "long"))
        self.assertEqual(parse("下单 晨光月卡 方式甲"), Turn("select", "morning", "方式甲"))
        self.assertEqual(parse("帮我换成远山，甲付"), Turn("select", "hills", "方式甲"))
        self.assertEqual(parse("不要晨光了，改成远山"), Turn("select", "hills"))
        self.assertEqual(parse("sample a 方式乙"), Turn("select", "sample", "方式乙"))
        self.assertEqual(parse("S.A"), Turn("select", "sample"))
        for text in ("sxa", "xs.a", "s.ab", "远山月卡未知版", "未知月卡", "远山月卡99元"):
            self.assertNotEqual(parse(text, "hills").kind, "select", text)

    def test_context_and_inquiries(self):
        self.assertEqual(parse("**晨光月卡 询价**"), Turn("price", "morning"))
        self.assertEqual(parse("第二个多少钱？"), Turn("price", "hills"))
        self.assertEqual(parse("远山质保多久", "morning"), Turn("warranty", "hills"))
        self.assertEqual(parse("多久保修", "morning"), Turn("warranty", "morning"))
        self.assertEqual(parse("什么购买条件？", "morning"), Turn("terms", "morning"))
        self.assertEqual(parse("那就方式甲吧", "morning"), Turn("select", method="方式甲"))
        self.assertEqual(parse("改用乙付"), Turn("select", method="方式乙"))
        self.assertEqual(parse("不要方式甲了改用方式乙"), Turn("select", method="方式乙"))
        self.assertEqual(parse("方式甲和方式乙都可以").kind, "payment_choice")
        self.assertEqual(parse("先别发码，我再看看").kind, "hold")
        self.assertEqual(parse("取消下单").kind, "cancel")

    def test_strict_confirm_and_paid(self):
        for text in ("确认", "发码吧", "嗯，发码吧", "确认订单", "发收款码", "确认购买"):
            self.assertEqual(parse(text), Turn("confirm"), text)
        for text in ("我付了", "我已付款", "已经支付成功", "我已经付了", "已转账", "我用方式乙付过了"):
            self.assertEqual(parse(text), Turn("paid"), text)
        for text in (
            "没确认",
            "如果说发码吧",
            "发码吗",
            "不要发码",
            "未付款",
            "没付",
            "确认订单？",
            "已付款？",
            "我是说已付款",
            "假如我已经付了呢",
            "我已付款 2",
            "已付款订单2",
            "订单号1",
            "1.2",
            "1元",
            "订单 2 方式甲",
            "3块",
            "第三个订单",
            "01",
            "好",
            "**确认**",
            "确认订单还是取消",
            "我已经付了，方式甲",
            "不想下单了",
            "",
            "我用方式乙没付过了",
            "假如我用方式乙付了",
            "方式乙付了吗",
        ):
            self.assertNotIn(parse(text).kind, ("confirm", "paid", "select"), text)


if __name__ == "__main__":
    unittest.main()
