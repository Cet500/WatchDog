import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT=Path(__file__).resolve().parents[2]


class VerificationGateTests(unittest.TestCase):
    def test_systemd_gate_requires_real_linux_environment_and_test_unit(self):
        with tempfile.TemporaryDirectory() as tmp:
            output=Path(tmp)/'evidence'
            result=subprocess.run([sys.executable,str(ROOT/'tools/verify.py'),
                '--suite','linux','--unit','watch-dog-acceptance-no-such-unit.service',
                '--config',str(Path(tmp)/'no-config.toml'),'--journal',str(Path(tmp)/'no-journal.db'),
                '--output',str(output)],cwd=ROOT,capture_output=True,text=True,timeout=10)
            self.assertTrue((output/'manifest.json').is_file(),result.stderr)
            report=json.loads((output/'manifest.json').read_text(encoding='utf-8'))
            self.assertEqual(result.returncode,2)
            self.assertEqual(report['status'],'BLOCKED')

    def test_missing_live_environment_is_blocked_not_pass_or_skip(self):
        with tempfile.TemporaryDirectory() as tmp:
            output=Path(tmp)/'evidence'
            result=subprocess.run([sys.executable,str(ROOT/'tools/verify.py'),
                '--suite','live','--docker-executable',str(Path(tmp)/'no-such-docker'),
                '--output',str(output)],cwd=ROOT,capture_output=True,text=True,timeout=10)
            self.assertTrue((output/'manifest.json').is_file(),result.stderr)
            report=json.loads((output/'manifest.json').read_text(encoding='utf-8'))
            self.assertEqual(result.returncode,2)
            self.assertEqual(report['status'],'BLOCKED')
            self.assertEqual(report['tests_run'],0)
            self.assertEqual(report['skipped'],[])


if __name__=='__main__': unittest.main()
