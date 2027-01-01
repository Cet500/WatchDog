from datetime import datetime, timezone
import importlib.util
from pathlib import Path
import tempfile
import unittest


@unittest.skipUnless(importlib.util.find_spec('django'),'Django integration requires the dev dependency group')
class DjangoReaderTests(unittest.TestCase):
    def _assert_active_views(self, path, spec):
        from dataclasses import replace
        from django.db import connections
        from watch_dog.config import Config
        from watch_dog.journal import Journal
        from watch_dog.model import ProbeResult

        other = replace(spec, definition_id='test-definition-b')

        def publish(item, result=None):
            with Journal(Config('django-test', path, 300, 600, (item,))) as journal:
                if result is not None:
                    journal.record(item, result, datetime.now(timezone.utc), 2)

        def diagnostic(item):
            with connections['watchdog_log'].cursor() as cursor:
                cursor.execute(
                    'SELECT check_id, definition_id, status, reason_code, last_checked_at, observed_at '
                    'FROM wd_active_latest_v1 WHERE check_id = %s AND definition_id = %s',
                    [item.id, item.definition_id],
                )
                return cursor.fetchall()

        publish(other, ProbeResult('ok', 'recovered', 'B is current'))
        with connections['watchdog_log'].cursor() as cursor:
            cursor.execute('SELECT definition_id FROM wd_latest_v1 WHERE check_id = %s '
                           'ORDER BY definition_id', [spec.id])
            self.assertEqual(cursor.fetchall(), [(spec.definition_id,), (other.definition_id,)])
        self.assertEqual(diagnostic(spec), [])
        current, = diagnostic(other)
        self.assertEqual(current[2:4], ('ok', 'recovered'))
        publish(spec)
        self.assertEqual(diagnostic(other), [])
        self.assertEqual(diagnostic(spec), [])
        publish(spec, ProbeResult('warn', 'slow', 'A returned'))
        current, = diagnostic(spec)
        self.assertEqual(current[2:4], ('warn', 'slow'))
        self.assertIsNone(connections['default'].connection)

    def test_real_django_reads_public_view_without_main_database(self):
        import django
        from django.conf import settings
        from django.db import connections, models, DatabaseError
        from watch_dog.config import Config,CheckSpec
        from watch_dog.journal import Journal
        from watch_dog.model import ProbeResult
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'history.db'
            spec=CheckSpec('mysql','mysql',True,5,None,'test-definition',{})
            cfg=Config('django-test',path,300,600,(spec,))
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
                with connections['watchdog_log'].cursor() as c:
                    c.execute('SELECT definition_id, status FROM wd_active_latest_v1 WHERE check_id = %s',[spec.id])
                    self.assertEqual(c.fetchall(),[(spec.definition_id,'fail')])
                with self.assertRaises(DatabaseError):
                    with connections['watchdog_log'].cursor() as c:
                        c.execute("DELETE FROM intervals")
                self._assert_active_views(path, spec)
            finally:
                connections['watchdog_log'].close()


if __name__=='__main__': unittest.main()
