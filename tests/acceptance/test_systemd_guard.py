from pathlib import Path
import tempfile
import unittest

from tools.live_stack import EnvironmentBlocked
from tools.systemd_smoke import validate_target


class SystemdGuardTests(unittest.TestCase):
    def test_only_explicit_acceptance_daemon_is_eligible(self):
        with tempfile.TemporaryDirectory() as tmp:
            config=Path(tmp)/'fixture.toml'; journal=Path(tmp)/'fixture.db'
            valid=['python','-m','watch_dog','run','--config',str(config)]
            args=['watch-dog-acceptance-fixture.service','acceptance-fixture',journal,journal,valid,config]
            self.assertIsNone(validate_target(*args))
            for offset,value in [(0,'site.service'),(1,'real-site'),(2,Path(tmp)/'other.db'),
                (4,['python','-m','unrelated','run','--config',str(config)]),
                (4,['python','other.py','-m','watch_dog','run','--config',str(config)]),
                (4,valid+['--config',str(Path(tmp)/'production.toml')]),
                (4,['python','-m','watch_dog','run','--config','fixture.toml']),
                (4,['python','-m','watch_dog','run','--config='+str(config)])]:
                wrong=args.copy(); wrong[offset]=value
                with self.subTest(value=str(value)),self.assertRaises(EnvironmentBlocked):
                    validate_target(*wrong)

    def test_replacement_must_write_after_its_own_baseline(self):
        from tools import systemd_smoke
        self.assertTrue(hasattr(systemd_smoke,'wait_for_progress'),'replacement progress check not implemented')
        with self.assertRaises(RuntimeError):
            systemd_smoke.wait_for_progress(22,lambda:11,lambda:22,lambda:True,timeout=.03)
        values=iter([11,11,12])
        self.assertEqual(systemd_smoke.wait_for_progress(22,lambda:next(values,12),lambda:22,lambda:True,timeout=1),(11,12))


if __name__=='__main__': unittest.main()
