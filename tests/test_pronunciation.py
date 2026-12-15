import unittest

from engine.rewrite import prompts, review
from engine.rewrite.pronunciation import MARK, RULES, find_risky

RU = "Это обычный русский текст для проверки, в нём достаточно слов, чтобы определить язык. " * 6


class PronunciationTests(unittest.TestCase):
    def test_default_prompts_carry_the_rules(self):
        for p in prompts.DEFAULT_PROMPTS:
            self.assertIn(MARK, p["text"])
            self.assertNotIn("@@", p["text"])
            self.assertIn("стрелка", p["text"])

    def test_custom_prompt_gets_rules(self):
        out = prompts.fill("Перепиши на {языке}, {слов} слов", language="ru", words="1000")
        self.assertIn(MARK, out)
        # правила уже есть — второй раз не добавляются
        self.assertEqual(out.count(MARK), prompts.fill(out, language="ru", words="1000").count(MARK))

    def test_finds_risky_words(self):
        found = find_risky(RU + "Старая стрелка часов замерла, а дома никого не было.")
        joined = " ".join(found)
        self.assertIn("«стрелка»", joined)
        self.assertIn("«дома»", joined)

    def test_hard_words_flagged_with_keep_note(self):
        """15.12: «варежку» не омограф, но диктор ошибся. Проверяющий видит слово; ключевой предмет сюжета — не меняет."""
        found = find_risky(RU + "Она вынимает из ведёрка серую варежку и протягивает девочке.")
        hit = [f for f in found if f.startswith("«варежку»")]
        self.assertTrue(hit)
        self.assertIn("НЕ меняй", hit[0])

    def test_rules_name_hard_words(self):
        from engine.rewrite.pronunciation import RULES

        self.assertIn("варежка", RULES)

    def test_non_russian_text_is_skipped(self):
        self.assertEqual(find_risky("The arrow was in the castle at home. " * 40), [])

    def test_review_asks_about_stress(self):
        self.assertIn("КРИТИЧНО", review._COMMON)
        self.assertIn("стрелка", review._COMMON)
        self.assertTrue(RULES)


if __name__ == "__main__":
    unittest.main()
