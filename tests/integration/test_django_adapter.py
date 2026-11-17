import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest


@unittest.skipUnless(importlib.util.find_spec('django'),'Django adapter test requires the dev dependency group')
class DjangoAdapterTests(unittest.TestCase):
    def test_real_orm_adapter_and_failed_django_setup_do_not_stop_observer(self):
        from watch_dog.config import load_config
        from watch_dog.runner import run_once
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            good=root/'good.py'
            good.write_text('''
import json
from dataclasses import asdict
from django.conf import settings
settings.configure(INSTALLED_APPS=[],DATABASES={'default':{'ENGINE':'django.db.backends.sqlite3','NAME':':memory:'}})
import django
django.setup()
from django.db import connection,models
from watch_dog.policies import evaluate_search
class Item(models.Model):
    visible=models.BooleanField(default=True)
    class Meta:
        app_label='adapter_fixture'
with connection.schema_editor() as schema:
    schema.create_model(Item)
Item.objects.create(visible=True)
Item.objects.create(visible=False)
expected=Item.objects.filter(visible=True).count()
result=evaluate_search(indexed=0,expected=expected,min_ratio=.5)
connection.close()
print(json.dumps(dict(kind='watch_dog.probe',version=1,**asdict(result))))
''',encoding='utf-8')
            bad=root/'bad.py'
            bad.write_text("import os; os.environ['DJANGO_SETTINGS_MODULE']='missing_adapter_fixture'; import django; django.setup()",encoding='utf-8')
            p=root/'config.toml'
            p.write_text('project_id="adapter-test"\njournal_path="history.db"\n'+''.join(
                '\n[[checks]]\nid='+json.dumps(cid)+'\nkind="command"\ntimeout_seconds=5\nargv='+json.dumps([sys.executable,str(script)])+'\n'
                for cid,script in [('orm',good),('broken_setup',bad)])+'\n[[checks]]\nid="disk"\nkind="disk"\n',encoding='utf-8')
            out=run_once(load_config(p))
            self.assertEqual([r['reason_code'] for r in out],['index_empty','execution_error','space_ok'])
            self.assertEqual([r['status'] for r in out],['fail','unknown','ok'])


if __name__=='__main__': unittest.main()
