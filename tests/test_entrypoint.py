"""docker-entrypoint.sh：令牌与 OSS 凭据从只读文件读入，冲突 / 缺失 / 空文件直接失败。"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@unittest.skipUnless(shutil.which("sh"), "需要 sh")
class EntrypointTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ep-")
        data = os.path.join(self.tmp, "data")
        os.makedirs(data)
        src = open(os.path.join(ROOT, "docker-entrypoint.sh"), encoding="utf-8").read()
        self.script = os.path.join(self.tmp, "ep.sh")
        with open(self.script, "w", encoding="utf-8") as fh:
            fh.write(src.replace("/data", data))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def secret(self, name: str, value: str) -> str:
        p = os.path.join(self.tmp, name)
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(value)
        return p

    def run_ep(self, env: dict) -> subprocess.CompletedProcess:
        cmd = ["sh", self.script, "sh", "-c",
               'printf "%s|%s|%s|%s" "$OSS_ACCESS_KEY_ID" "$OSS_ACCESS_KEY_SECRET" '
               '"${OSS_ACCESS_KEY_ID_FILE:-unset}" "$BRANDVAULT_API_TOKEN"']
        return subprocess.run(cmd, env={"PATH": os.environ["PATH"], **env}, capture_output=True, text=True, timeout=20)

    def test_reads_oss_and_token_files(self):
        r = self.run_ep({"OSS_ACCESS_KEY_ID_FILE": self.secret("id", "AKID\r\n"),
                         "OSS_ACCESS_KEY_SECRET_FILE": self.secret("sec", "S3CRET\n"),
                         "BRANDVAULT_API_TOKEN_FILE": self.secret("tok", "tok123\n")})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout, "AKID|S3CRET|unset|tok123")  # 去掉换行；*_FILE 变量不再暴露给应用

    def test_conflict_missing_and_empty_fail_without_leaking(self):
        cases = [
            ({"OSS_ACCESS_KEY_ID_FILE": self.secret("id", "AKID"), "OSS_ACCESS_KEY_ID": "plain"}, "只能设置一个"),
            ({"OSS_ACCESS_KEY_SECRET_FILE": os.path.join(self.tmp, "nope")}, "不可读"),
            ({"OSS_ACCESS_KEY_SECRET_FILE": self.secret("empty", "\n")}, "为空"),
        ]
        for env, needle in cases:
            r = self.run_ep(env)
            self.assertNotEqual(r.returncode, 0, env)
            self.assertIn(needle, r.stderr)
            self.assertNotIn("AKID", r.stderr + r.stdout)


if __name__ == "__main__":
    unittest.main()
