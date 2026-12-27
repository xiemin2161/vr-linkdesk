import unittest

import desk


class SleepMenuTests(unittest.TestCase):
    def setUp(self):
        self.tree = dict(ok=True, packageName=desk._SETTINGS_PACKAGE, nodes=[])
        self.add("selector", viewIdResourceName="settings_auto_sleep")
        self.add("value", parentNodeId="n_selector", text="永不")

    def add(self, name, **fields):
        self.tree["nodes"].append(dict(id="n_" + name, packageName=desk._SETTINGS_PACKAGE,
                                        visibleToUser=True, enabled=True, clickable=True,
                                        actions=[dict(id=16)], windowId=fields.pop("windowId", 1), **fields))

    def popup(self):
        for key, text in zip(("10", "30", "60", "300", "never"), ("10 秒", "30 秒", "1 分钟", "5 分钟", "永不")):
            self.add(key, windowId=2, parentNodeId="n_menu")
            self.add("label" + key, windowId=2, parentNodeId="n_" + key, text=text)

    def test_selector_then_all_choices(self):
        self.assertEqual(desk._sleep_controls(self.tree, "10"), ("n_selector", False))
        self.popup()
        for seconds in desk._SLEEP_LEVELS:
            self.assertEqual(desk._sleep_controls(self.tree, seconds), ("n_" + seconds, True))

    def test_reject_cross_window_sleep_button(self):
        self.popup()
        next(n for n in self.tree["nodes"] if n["id"] == "n_10")["windowId"] = 3
        self.assertIsNone(desk._sleep_controls(self.tree, "10"))

    def test_reject_incomplete_or_split_menu(self):
        self.popup()
        self.tree["nodes"][-2]["parentNodeId"] = "n_other"
        self.assertIsNone(desk._sleep_controls(self.tree, "10"))
        self.tree["nodes"].pop()
        self.assertIsNone(desk._sleep_controls(self.tree, "10"))

    def test_other_selection_or_duplicate_selector(self):
        self.tree["nodes"][1]["text"] = "30 秒"
        self.assertIsNone(desk._sleep_controls(self.tree, "10"))
        self.assertEqual(desk._sleep_controls(self.tree, "10", "30"), ("n_selector", False))
        self.add("other", viewIdResourceName="settings_auto_sleep")
        self.assertIsNone(desk._sleep_controls(self.tree, "10", "30"))

    def test_reject_wrong_package_and_truncation(self):
        self.popup()
        for patch in (dict(packageName="other"), dict(truncated=True), dict(ok=False)):
            self.assertIsNone(desk._sleep_controls({**self.tree, **patch}, "30"))
