# -*- coding: utf-8 -*-
"""tests/test_check_tool.py — tools/check.py 的目录剪枝规则（第七批 O1）

背景：build_venv/（torch-free 构建 venv，由 tools/build_exe.py 生成）不在
SKIP_DIRS 里，体检把 site-packages 里 800+ 个 CRLF 文件全报成告警，真实问题
被淹没；而且旧实现 rglob 先遍历再过滤，白走上万个文件。

契约：
  • skip_dir(name)：固定名单 + 两个模式（*venv / build_* / dist_*），纯函数
  • iter_files()：目录层剪枝，绝不产出被跳过目录下的文件；根目录 settings.json
    不参与（运行时用户数据）；遍历顺序确定（自顶向下、同级按名排序）
"""
import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def _load_check():
    spec = importlib.util.spec_from_file_location("ocmt_check_tool",
                                                   ROOT / "tools" / "check.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)       # 只定义函数，main() 不会执行
    return mod


class SkipDirTest(unittest.TestCase):
    def setUp(self):
        self.check = _load_check()

    def test_generated_dirs_skipped(self):
        for name in ("build_venv", "my_venv", ".venv", "venv", "VENV",
                     "build", "build_components", "dist", "dist_release",
                     "_internal", "runtime", "node_modules", "__pycache__"):
            self.assertTrue(self.check.skip_dir(name), f"应跳过：{name}")

    def test_source_dirs_kept(self):
        for name in ("tests", "tools", "webview", "docs", "assets", ".github",
                     "locales", "js", "css", "buildnotes", "distribute"):
            self.assertFalse(self.check.skip_dir(name), f"不应跳过：{name}")

    def test_git_and_tool_caches_skipped(self):
        for name in (".git", ".ruff_cache", ".pytest_cache", ".mypy_cache", ".vscode"):
            self.assertTrue(self.check.skip_dir(name), f"应跳过：{name}")

    def test_empty_and_none(self):
        self.assertFalse(self.check.skip_dir(""))
        self.assertFalse(self.check.skip_dir(None))


class IterFilesPruneTest(unittest.TestCase):
    def setUp(self):
        self.check = _load_check()
        self.tmp = Path(tempfile.mkdtemp(prefix="ocmt_check_"))
        self.addCleanup(mock.patch.stopall)
        patcher = mock.patch.object(self.check, "ROOT", self.tmp)
        patcher.start()

    def tearDown(self):
        for f in sorted(self.tmp.rglob("*"), reverse=True):
            try:
                f.unlink() if f.is_file() else f.rmdir()
            except OSError:
                pass
        try:
            self.tmp.rmdir()
        except OSError:
            pass

    def _touch(self, rel: str) -> Path:
        p = self.tmp / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x\n", encoding="utf-8")
        return p

    def test_prunes_generated_dirs(self):
        self._touch("a.py")
        self._touch("tests/test_x.py")
        self._touch("build_venv/Lib/site-packages/pkg/mod.py")
        self._touch(".venv/Lib/site-packages/pkg/mod.py")
        self._touch("build_release/x.py")
        self._touch("dist_thing/y.py")
        self._touch(".git/hooks/x.py")
        got = [p.relative_to(self.tmp).as_posix()
               for p in self.check.iter_files((".py",))]
        self.assertEqual(got, ["a.py", "tests/test_x.py"])

    def test_root_settings_json_excluded_but_nested_kept(self):
        self._touch("settings.json")
        self._touch("webview/settings.json")
        self._touch("webview/locales/zh.json")
        got = [p.relative_to(self.tmp).as_posix()
               for p in self.check.iter_files((".json",))]
        # 自顶向下：父目录的文件先于子目录；同一目录内按文件名排序
        self.assertEqual(got, ["webview/settings.json", "webview/locales/zh.json"])

    def test_suffix_filter_case_insensitive_and_sorted(self):
        self._touch("b.PY")
        self._touch("a.py")
        self._touch("c.txt")
        got = [p.name for p in self.check.iter_files((".py",))]
        self.assertEqual(got, ["a.py", "b.PY"])

    def test_real_repo_never_yields_venv_or_build_outputs(self):
        """对着真实仓库跑一遍：产出里绝不能出现 build_venv / dist / build。"""
        check = _load_check()
        seen = [p.relative_to(check.ROOT).parts[0] for p in check.iter_files((".py", ".js", ".json", ".md"))]
        for bad in ("build_venv", "build", "dist", "models", "logs", "outputs", ".git"):
            self.assertNotIn(bad, seen, f"iter_files 不应进入 {bad}/")


class VersionCheckIpTest(unittest.TestCase):
    """check_version 不得把 IPv4 字面量（127.0.0.1）当成版本漂移。"""

    def setUp(self):
        self.check = _load_check()
        self.tmp = Path(tempfile.mkdtemp(prefix="ocmt_ver_"))
        patcher = mock.patch.object(self.check, "ROOT", self.tmp)
        patcher.start()
        self.addCleanup(patcher.stop)
        (self.tmp / "version.py").write_text('APP_VERSION = "1.9.0"\n', encoding="utf-8")

    def tearDown(self):
        for f in sorted(self.tmp.rglob("*"), reverse=True):
            try:
                f.unlink() if f.is_file() else f.rmdir()
            except OSError:
                pass
        try:
            self.tmp.rmdir()
        except OSError:
            pass

    def _readme(self, text: str):
        (self.tmp / "README.md").write_text(text, encoding="utf-8")
        self.check.warnings.clear()
        self.check.errors.clear()
        self.check.check_version()
        return list(self.check.warnings), list(self.check.errors)

    def test_ipv4_is_not_a_version(self):
        warns, errs = self._readme(
            "只绑定 127.0.0.1、校验 Host/Origin\n\n"
            "curl -s http://127.0.0.1:8770/api/openapi.json\n\n"
            "当前版本 v1.9.0\n")
        self.assertEqual((warns, errs), ([], []))

    def test_real_drift_still_warned(self):
        warns, _ = self._readme("当前版本 v1.8.0\n")
        self.assertEqual(len(warns), 1)
        self.assertIn("1.8.0", warns[0])


if __name__ == "__main__":
    unittest.main()
