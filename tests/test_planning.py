"""Offline task suggestions use no client connection or model menu."""
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from doubao_client_mcp.planning import INTENTS, plan


class PlanningTests(unittest.TestCase):
    def test_single_chat_and_model_strategy(self):
        for question, intent, strategy in [
            ("聊聊你喜欢的书", "chat", "balanced"),
            ("请翻译成英文", "chat", "fast"),
            ("Give me a quick answer", "chat", "fast"),
            ("逐步推导这个公式", "reasoning", "reasoning"),
            ("Prove the theorem", "reasoning", "reasoning"),
            ("用 Python 写一个排序函数", "code", "code"),
            ("请给我一个Python函数", "code", "code"),
            ("写一个自动化脚本", "code", "code"),
            ("Debug my SQL query", "code", "code"),
        ]:
            with self.subTest(question=question):
                p = plan(question)
                self.assertEqual((p["intent"], p["strategy"]), (intent, strategy))
                self.assertEqual((p["tool"], p["mode"], p["estimated_calls"]), ("doubao_ask", "chat", 1))
                for k in ("model", "skill", "env", "web_search"):
                    self.assertIsNone(p[k])

    def test_web_search_and_independent_research(self):
        for question in ("联网查一下最新政策", "查一下今天的天气", "联网搜一下如何制作视频",
                         "不要生成图片，联网调研市场情况", "Search the web for today's weather"):
            p = plan(question)
            self.assertEqual((p["intent"], p["tool"], p["strategy"]), ("web", "doubao_ask", "research"))
            self.assertIs(p["web_search"], True)
            self.assertEqual(p["estimated_calls"], 1)
        for question in ("深度调研行业变化", "查找资料并交叉核实来源", "Cross-check multiple sources"):
            p = plan(question)
            self.assertEqual((p["intent"], p["tool"]), ("research", "doubao_research"))
            self.assertIs(p["web_search"], True)
            self.assertEqual(p["estimated_calls"], 3)
            self.assertIsNone(p["strategy"])

    def test_attachments_and_cloud(self):
        self.assertEqual(plan("总结内容", has_files=True)["intent"], "files")
        self.assertEqual(plan("根据附件提取结论")["intent"], "files")
        self.assertEqual(plan("Summarize the attached PDF")["intent"], "files")
        self.assertEqual(plan("检索附件中的调研资料")["intent"], "files")
        self.assertEqual(plan("根据附件联网查资料", has_files=True)["intent"], "web")
        for question in ("在云电脑运行附件中的脚本", "Run my script on a cloud PC"):
            p = plan(question, has_files=True)
            self.assertEqual((p["intent"], p["tool"], p["mode"], p["env"]),
                             ("cloud", "doubao_cloud_run", "work", "cloud"))
            self.assertEqual(p["estimated_calls"], 1)
            self.assertIsNone(p["strategy"])

    def test_single_media_creation(self):
        for question, intent, skill in [
            ("帮我画一张小猫海报", "image", "图片生成"),
            ("请画一只橘猫", "image", "图片生成"),
            ("请帮我生成一张猫的图", "image", "图片生成"),
            ("生成视频封面", "image", "图片生成"),
            ("Generate an image of a fox", "image", "图片生成"),
            ("Generate an image for my video", "image", "图片生成"),
            ("Make a video from this image", "video", "视频生成"),
            ("请制作一段讲解四季变化的短视频", "video", "视频生成"),
            ("Create a 5 second video of a cat", "video", "视频生成"),
            ("不要生成视频，请画一张图", "image", "图片生成"),
            ("Don't generate a picture, make a video instead", "video", "视频生成"),
        ]:
            with self.subTest(question=question):
                p = plan(question)
                self.assertEqual((p["intent"], p["skill"]), (intent, skill))
                self.assertEqual((p["tool"], p["mode"], p["estimated_calls"]), ("doubao_ask", "chat", 1))
                self.assertIsNone(p["strategy"])

    def test_topics_negation_and_text_deliverables(self):
        for question in (
            "请总结视频里的内容", "写一段视频生成提示词", "给我生成一个视频脚本", "做一个视频分析",
            "怎么生成一张图片？", "不要生成图片和视频，只写文字", "生成一张数据表",
            "什么是云电脑", "解释一下在云电脑上运行脚本的原理", "不用云电脑运行程序", "云电脑能运行程序吗",
            "教我在云电脑上运行脚本", "不想联网调研", "介绍一下联网搜索", "请翻译 Generate a video",
            "不需要联网检索，只看已有材料", "别让多个模型回答", "多模型评审有什么区别",
            "How do I run tests on a cloud computer?", "Do not search the web",
            "Write a prompt to generate a video", "What is deep research?",
        ):
            with self.subTest(question=question):
                p = plan(question)
                self.assertEqual(p["intent"], "chat")
                self.assertIsNone(p["skill"])
                self.assertIsNone(p["web_search"])
        self.assertEqual(plan("写一段 Python 代码生成图片")["intent"], "code")
        self.assertEqual(plan("用 Python 实现交叉验证")["intent"], "code")
        self.assertEqual(plan("禁止联网，查资料仅限附件", has_files=True)["intent"], "files")

    def test_panel_counts_synthesis_and_models(self):
        for question in ("请让两个模型分别评审方案", "Ask two models to evaluate the plan"):
            p = plan(question)
            self.assertEqual((p["intent"], p["tool"], p["estimated_calls"]), ("panel", "doubao_panel", 3))
            self.assertIsNone(p["web_search"])
        models = ["A", "B", "C"]
        self.assertEqual(plan("简单说说", models=models)["intent"], "panel")
        for intent in ("panel", "research"):
            self.assertEqual(plan("x", intent=intent, models=models)["estimated_calls"], 4)
            self.assertEqual(plan("x", intent=intent, models=models, synthesize=False)["estimated_calls"], 3)
        self.assertEqual(models, ["A", "B", "C"])

    def test_full_workflow_signals(self):
        self.assertEqual(plan("整理这批文档")["intent"], "files")
        self.assertEqual(plan("重要决策分析")["intent"], "panel")
        self.assertEqual(plan("最新行业动态")["intent"], "web")
        self.assertEqual(plan("三个模型独立评审")["estimated_calls"], 4)
        self.assertEqual(plan("两个模型联网检索")["intent"], "research")

    def test_explicit_choices_take_precedence(self):
        p = plan("在云电脑运行测试", intent="chat", model="Custom model")
        self.assertEqual((p["intent"], p["model"], p["strategy"]), ("chat", "Custom model", None))
        self.assertEqual(p["reason_code"], "explicit")
        self.assertEqual(plan("请帮我调试", strategy="fast")["strategy"], "fast")
        self.assertEqual(plan("你好", strategy="auto")["strategy"], "auto")
        with self.assertRaises(ValueError):
            plan("x", intent="unknown")

    def test_serializable_and_no_prompt_echo(self):
        for intent in INTENTS:
            p = plan("sensitive-fragment", intent=intent)
            self.assertNotIn("sensitive-fragment", json.dumps(p, ensure_ascii=False))
            self.assertTrue(p["reason_code"] and p["reason"])
            self.assertEqual(p, plan("sensitive-fragment", intent=intent))


if __name__ == "__main__":
    unittest.main()
