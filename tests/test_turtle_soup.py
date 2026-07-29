import asyncio
import importlib.util
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path


PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def install_astrbot_stubs():
    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    event_module = types.ModuleType("astrbot.api.event")
    star_module = types.ModuleType("astrbot.api.star")

    class DummyLogger:
        def info(self, *args, **kwargs):
            pass

        def warning(self, *args, **kwargs):
            pass

        def error(self, *args, **kwargs):
            pass

    class AstrBotConfig(dict):
        pass

    class AstrMessageEvent:
        pass

    class EventMessageType:
        ALL = "all"

    class Filter:
        @staticmethod
        def command(_name):
            return lambda function: function

        @staticmethod
        def event_message_type(_kind):
            return lambda function: function

    Filter.EventMessageType = EventMessageType

    class Context:
        pass

    class Star:
        def __init__(self, context):
            self.context = context

    def register(*_args, **_kwargs):
        return lambda cls: cls

    api.AstrBotConfig = AstrBotConfig
    api.logger = DummyLogger()
    event_module.AstrMessageEvent = AstrMessageEvent
    event_module.filter = Filter()
    star_module.Context = Context
    star_module.Star = Star
    star_module.register = register

    sys.modules.update(
        {
            "astrbot": astrbot,
            "astrbot.api": api,
            "astrbot.api.event": event_module,
            "astrbot.api.star": star_module,
        }
    )


install_astrbot_stubs()
spec = importlib.util.spec_from_file_location(
    "standalone_turtle_soup", PLUGIN_ROOT / "main.py"
)
plugin_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin_module)
TurtleSoupPlugin = plugin_module.TurtleSoupPlugin


class FakeResult:
    def __init__(self, text):
        self.text = text
        self.markdown = False

    def use_markdown(self, enabled):
        self.markdown = bool(enabled)
        return self


class At:
    def __init__(self, target):
        self.qq = target


class FakeEvent:
    def __init__(
        self,
        message,
        *,
        platform="aiocqhttp",
        group_id="10001",
        sender_id="20001",
        private=False,
        mention=False,
    ):
        self.message_str = message
        self._platform = platform
        self._group_id = group_id
        self._sender_id = sender_id
        self._private = private
        self._messages = [At("bot-id")] if mention else []
        raw = {
            "message_type": "private" if private else "group",
            "group_id": group_id,
        }
        if platform.startswith("qq_official"):
            raw = {"group_openid": group_id} if not private else {}
        self.message_obj = types.SimpleNamespace(
            raw_message=raw,
            self_id="bot-id",
            message=self._messages,
        )
        self.unified_msg_origin = f"{platform}:{group_id}:{sender_id}"
        self.stopped = False

    def get_platform_name(self):
        return self._platform

    def get_group_id(self):
        return None if self._private else self._group_id

    def get_sender_id(self):
        return self._sender_id

    def get_sender_name(self):
        return "测试玩家"

    def get_self_id(self):
        return "bot-id"

    def get_messages(self):
        return self._messages

    def is_private_chat(self):
        return self._private

    def is_admin(self):
        return False

    def plain_result(self, text):
        return FakeResult(text)

    def stop_event(self):
        self.stopped = True


class FakeCompletion:
    role = "assistant"

    def __init__(self, text):
        self.completion_text = text


class FakeProvider:
    def __init__(self):
        self.responses = []
        self.calls = []

    async def text_chat(self, **kwargs):
        self.calls.append(kwargs)
        if not self.responses:
            raise AssertionError("缺少测试 LLM 响应")
        return FakeCompletion(self.responses.pop(0))


class FakeContext:
    def __init__(self, provider):
        self.provider = provider

    def get_using_provider(self, **_kwargs):
        return self.provider


async def collect(async_generator):
    return [item async for item in async_generator]


class TurtleSoupPluginTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.provider = FakeProvider()
        config = {
            "turtle_soup": {
                "max_hints": 1,
                "generation_retries": 0,
                "answer_threshold": 85,
                "enable_quality_review": False,
            }
        }
        self.plugin = TurtleSoupPlugin(FakeContext(self.provider), config)
        self.plugin.data_dir = self.temp_dir.name
        self.plugin.data_file = str(Path(self.temp_dir.name) / "sessions.json")
        await self.plugin.initialize()

    async def asyncTearDown(self):
        await self.plugin.terminate()
        self.temp_dir.cleanup()

    async def test_onebot_full_game_flow(self):
        self.provider.responses.append(
            json.dumps(
                {
                    "title": "沉默的电话",
                    "surface": "男人接到一通沉默电话后笑了，并立即报警。",
                    "truth": "失踪的女儿用敲击暗号报平安，背景广播暴露了位置。",
                    "key_points": ["女儿失踪", "敲击暗号", "广播定位"],
                    "hints": ["注意电话里的背景声音。"],
                },
                ensure_ascii=False,
            )
        )
        event = FakeEvent("/开汤 普通")
        start_results = await collect(self.plugin.turtle_soup_start(event))
        self.assertIn("正在生成并审核", start_results[0].text)
        self.assertIn("沉默的电话", start_results[-1].text)
        self.assertFalse(start_results[-1].markdown)

        self.provider.responses.append('{"verdict":"是"}')
        event.message_str = "/问汤 打电话的是他的家人吗？"
        ask_results = await collect(self.plugin.turtle_soup_ask(event))
        self.assertIn("裁定：是", ask_results[0].text)
        session = self.plugin.sessions[self.plugin._session_key(event)]
        self.assertNotIn("user_id", session["history"][-1])
        self.assertNotIn("user_name", session["history"][-1])

        self.provider.responses.append(
            '{"score":96,"correct":true,"feedback":"已经还原真相"}'
        )
        event.message_str = "/猜汤 失踪女儿用暗号报平安，广播暴露位置"
        guess_results = await collect(self.plugin.turtle_soup_guess(event))
        self.assertIn("还原成功", guess_results[0].text)
        self.assertNotIn("user_id", session["history"][-1])
        self.assertNotIn("user_name", session["history"][-1])
        self.assertEqual(
            self.plugin.sessions[self.plugin._session_key(event)]["status"], "solved"
        )

    async def test_platform_sessions_are_isolated(self):
        onebot = FakeEvent("/海龟汤", platform="aiocqhttp", group_id="same")
        official = FakeEvent(
            "/海龟汤", platform="qq_official", group_id="same"
        )
        self.assertEqual(self.plugin._session_key(onebot), "onebot:group:same")
        self.assertEqual(
            self.plugin._session_key(official), "qq_official:group:same"
        )

    async def test_recent_story_is_rejected_and_regenerated(self):
        self.plugin.generation_retries = 1
        self.plugin.recent_puzzle_limit = 12
        self.plugin.similarity_threshold = 68
        self.plugin.recent_puzzles = [{
            "title": "午夜电话",
            "surface": "男人接到沉默电话后笑了，并立即报警。",
            "truth": "失踪女儿用敲击暗号报平安，背景广播暴露了位置。",
            "diversity_tags": ["电话", "失踪亲属", "敲击暗号", "背景音定位"],
            "created_at": 1,
        }]
        self.provider.responses.extend([
            json.dumps({
                "title": "沉默来电",
                "surface": "父亲接到没有人说话的电话后笑了，然后报警。",
                "truth": "失踪女儿敲击电话发出暗号，车站广播让父亲知道了位置。",
                "key_points": ["失踪女儿", "敲击暗号", "背景广播定位"],
                "hints": ["注意背景声音"],
                "diversity_tags": ["电话", "失踪亲属", "敲击暗号", "背景音定位"],
            }, ensure_ascii=False),
            json.dumps({
                "title": "倒着摆放的奖杯",
                "surface": "比赛结束后，裁判看到奖杯倒着放，立刻宣布无人作弊。",
                "truth": "户外定向赛用奖杯底部反光确认日照方向，摆放状态证明终点记录未被调换。",
                "key_points": ["户外定向赛", "奖杯底部反光", "验证记录顺序"],
                "hints": ["奖杯也是一种测量工具"],
                "diversity_tags": ["体育活动", "竞争对手", "光线方向", "流程验证"],
            }, ensure_ascii=False),
        ])

        result = await self.plugin._generate(FakeEvent("/开汤"), "normal")

        self.assertEqual(result["title"], "倒着摆放的奖杯")
        entry = self.plugin._remember_puzzle(result)
        self.assertIs(self.plugin.recent_puzzles[-1], entry)
        self.assertEqual(entry["diversity_tags"], result["diversity_tags"])

    async def test_quality_review_rejects_and_rewrites_candidate(self):
        self.plugin.enable_quality_review = True
        self.plugin.quality_threshold = 80
        self.plugin.reference_example_count = 0
        self.plugin.generation_retries = 1
        weak = {
            "title": "突然关灯",
            "surface": "男人看见灯灭了，立刻知道同事在说谎。",
            "truth": "因为他知道同事会在某个时间关灯，所以断定对方说谎。",
            "key_points": ["同事关灯", "男人知道时间"],
            "hints": ["注意灯熄灭的时间"],
            "diversity_tags": ["办公室", "同事", "关灯时间", "识破谎言"],
        }
        strong = {
            "title": "提前归还的钥匙",
            "surface": "档案室尚未闭馆，管理员看到一把已经归还的钥匙，立即暂停了当天的借阅。",
            "truth": "钥匙牌只能在闭馆清点时由值班员翻面。它提前以归还面出现，说明有人用复制钥匙进入后又伪造归还记录；管理员因此封存借阅记录。",
            "key_points": ["钥匙牌只在闭馆时翻面", "状态提前出现", "复制钥匙与伪造记录"],
            "hints": ["异常不在钥匙本身，而在它本应出现的时间"],
            "diversity_tags": ["档案室", "管理员", "流程状态", "时间异常"],
        }
        failed_review = {
            "logic_score": 52,
            "fairness_score": 40,
            "playability_score": 55,
            "uniqueness_score": 35,
            "hint_score": 60,
            "overall_score": 48,
            "pass": False,
            "problems": ["男人为何知道关灯时间没有可追问依据"],
            "rewrite_advice": "加入公开可验证的工作流程，并让异常状态指向唯一原因",
        }
        passed_review = {
            "logic_score": 91,
            "fairness_score": 84,
            "playability_score": 89,
            "uniqueness_score": 86,
            "hint_score": 88,
            "overall_score": 88,
            "pass": True,
            "problems": [],
            "rewrite_advice": "可以发布",
        }
        self.provider.responses.extend([
            json.dumps(weak, ensure_ascii=False),
            json.dumps(failed_review, ensure_ascii=False),
            json.dumps(strong, ensure_ascii=False),
            json.dumps(passed_review, ensure_ascii=False),
        ])

        result = await self.plugin._generate(FakeEvent("/开汤"), "normal")

        self.assertEqual(result["title"], "提前归还的钥匙")
        self.assertTrue(result["quality_review"]["passed"])
        self.assertEqual(result["quality_review"]["overall_score"], 88)
        first_prompt = self.provider.calls[0]["prompt"]
        self.assertIn("输出前必须在内部逐项通过以下门槛", first_prompt)
        self.assertIn("尝试至少两个替代解释", first_prompt)
        rewrite_prompt = self.provider.calls[2]["prompt"]
        self.assertIn("男人为何知道关灯时间没有可追问依据", rewrite_prompt)
        self.assertIn("加入公开可验证的工作流程", rewrite_prompt)

    async def test_official_result_uses_markdown_controls(self):
        event = FakeEvent("/海龟汤", platform="qq_official")
        result = self.plugin._result(
            event,
            "海龟汤",
            "开始游戏",
            (("难度", "普通"),),
            (("/开汤", "开始游戏", True),),
        )
        self.assertTrue(result.markdown)
        self.assertIn("qqbot-cmd-input", result.text)
        self.assertIn("%2F%E5%BC%80%E6%B1%A4", result.text)

    async def test_natural_input_only_handles_group_mention(self):
        base_event = FakeEvent("普通消息", mention=False)
        key = self.plugin._session_key(base_event)
        self.plugin.sessions[key] = {
            "session_id": "session-1",
            "status": "active",
            "title": "测试题",
            "surface": "这是一个足够长的测试题面。",
            "truth": "这是一个足够长的标准答案。",
            "key_points": ["关键点"],
            "hints": ["提示"],
            "creator_id": "20001",
            "created_at": 1,
            "updated_at": asyncio.get_running_loop().time() + time_offset(),
            "question_count": 0,
            "guess_count": 0,
            "hint_index": 0,
            "history": [],
            "difficulty": "normal",
        }
        ignored = await collect(self.plugin.turtle_soup_natural_input(base_event))
        self.assertEqual(ignored, [])
        self.assertFalse(base_event.stopped)

        for command_text in (
            "[At:bot-id] /签到",
            "[At:bot-id] ／帮助",
            "[At:bot-id] !help",
            "[At:bot-id] 签到",
            "[At:bot-id] 猜拳 石头",
        ):
            command_event = FakeEvent(command_text, mention=True)
            command_result = await collect(
                self.plugin.turtle_soup_natural_input(command_event)
            )
            self.assertEqual(command_result, [], command_text)
            self.assertFalse(command_event.stopped, command_text)

        mention_event = FakeEvent(
            "[At:bot-id] 对方认识男人吗？", mention=True
        )
        self.provider.responses.append('{"verdict":"是"}')
        handled = await collect(
            self.plugin.turtle_soup_natural_input(mention_event)
        )
        self.assertIn("裁定：是", handled[0].text)
        self.assertTrue(mention_event.stopped)

        guess_event = FakeEvent(
            "[At:bot-id] 猜：他接到了普通推销电话", mention=True
        )
        self.provider.responses.append(
            '{"score":35,"correct":false,"feedback":"还缺少关键原因"}'
        )
        guess_result = await collect(
            self.plugin.turtle_soup_natural_input(guess_event)
        )
        self.assertIn("还没有完全猜中", guess_result[0].text)
        self.assertTrue(guess_event.stopped)


def time_offset():
    # Convert the monotonic test clock to a safely non-expired wall-clock value.
    import time

    return time.time() - asyncio.get_running_loop().time()


class PackageFilesTests(unittest.TestCase):
    def test_schema_and_metadata_versions(self):
        schema = json.loads((PLUGIN_ROOT / "_conf_schema.json").read_text("utf-8"))
        self.assertIn("enable_onebot", schema["turtle_soup"]["items"])
        self.assertIn("recent_puzzle_limit", schema["turtle_soup"]["items"])
        self.assertIn("similarity_threshold", schema["turtle_soup"]["items"])
        self.assertIn("generation_message", schema["turtle_soup"]["items"])
        self.assertIn("enable_quality_review", schema["turtle_soup"]["items"])
        self.assertIn("quality_threshold", schema["turtle_soup"]["items"])
        self.assertIn("reference_example_count", schema["turtle_soup"]["items"])
        self.assertIn("quality_review_prompt", schema["turtle_soup"]["items"])
        metadata = (PLUGIN_ROOT / "metadata.yaml").read_text("utf-8")
        self.assertIn("version: v1.2.1", metadata)
        self.assertIn("- aiocqhttp", metadata)

    def test_quality_reference_dataset(self):
        payload = json.loads(
            (PLUGIN_ROOT / "turtle_soup_quality_cases.json").read_text("utf-8")
        )
        self.assertGreaterEqual(len(payload["cases"]), 12)
        for item in payload["cases"]:
            self.assertTrue(item["mechanism"])
            self.assertTrue(item["fair_clues"])
            self.assertTrue(item["reasoning_chain"])


if __name__ == "__main__":
    unittest.main()
