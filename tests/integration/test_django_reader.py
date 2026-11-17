from datetime import datetime, timezone
import importlib.util
from pathlib import Path
import tempfile
import unittest


@unittest.skipUnless(importlib.util.find_spec('django'),'Django integration requires the dev dependency group')
class DjangoReaderTests(unittest.TestCase):
    def test_real_django_reads_public_view_without_main_database(self):
        from contextlib import closing
        import django
        from django.conf import settings
        from django.db import connections, models, DatabaseError
        from watch_dog.config import Config,CheckSpec
        from watch_dog.journal import Journal
        from watch_dog.model import ProbeResult
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'history.db'
            cfg=Config('django-test',path,300,600,())
            spec=CheckSpec('mysql','mysql',True,5,None,'test-definition',{})
            with Journal(cfg) as journal:
                journal.record(spec,ProbeResult('fail','timeout','Main DB is unavailable'),datetime.now(timezone.utc),2)
            if not settings.configured:
                settings.configure(INSTALLED_APPS=[],DATABASES={
                    'default':{'ENGINE':'django.db.backends.dummy'},
                    'watchdog_log':{'ENGINE':'django.db.backends.sqlite3','NAME':path.as_uri()+'?mode=ro','OPTIONS':{'uri':True}},
                })
                django.setup()
            class SeenCheck(models.Model):
                check_id=models.TextField()
                status=models.TextField()
                reason_code=models.TextField()
                class Meta:
                    app_label='watchdog_reader_test'
                    managed=False
                    db_table='wd_latest_v1'
            try:
                obj=SeenCheck.objects.using('watchdog_log').get(check_id='mysql')
                self.assertEqual(obj.status,'fail')
                self.assertEqual(obj.reason_code,'timeout')
                self.assertIsNone(connections['default'].connection)
                with self.assertRaises(DatabaseError):
                    with connections['watchdog_log'].cursor() as c:
                        c.execute("DELETE FROM intervals")
            finally:
                connections.close_all()


if __name__=='__main__': unittest.main()
