"""Run real tests, persist machine-readable evidence, never manufacture PASS."""
import argparse
from datetime import datetime,timezone
import importlib.metadata
import json
from pathlib import Path
import platform
import sys
import unittest
import xml.etree.ElementTree as ET

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))


class EvidenceResult(unittest.TextTestResult):
    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        self.records={}

    def startTest(self,test):
        super().startTest(test)
        self.records[test.id()]={'state':'success','detail':''}

    def addFailure(self,test,err):
        super().addFailure(test,err)
        self.records[test.id()]={'state':'failure','detail':self._exc_info_to_string(err,test)}

    def addError(self,test,err):
        super().addError(test,err)
        self.records[test.id()]={'state':'error','detail':self._exc_info_to_string(err,test)}

    def addSkipped(self,test,reason):
        super().addSkipped(test,reason)
        self.records[test.id()]={'state':'skipped','detail':reason}

    def addSubTest(self,test,subtest,err):
        super().addSubTest(test,subtest,err)
        if err:
            self.records[test.id()]={'state':'failure','detail':self._exc_info_to_string(err,subtest)}


def run_tests(suite,output,scope):
    output.mkdir(parents=True,exist_ok=True)
    with (output/'tests.log').open('w',encoding='utf-8') as log:
        result=unittest.TextTestRunner(stream=log,verbosity=2,resultclass=EvidenceResult).run(suite)
    passed=result.wasSuccessful() and not result.skipped and result.testsRun>0
    manifest={
        'generated_at':datetime.now(timezone.utc).isoformat(),
        'command':sys.argv,'python':sys.version,'platform':platform.platform(),
        'tests_run':result.testsRun,'failures':len(result.failures),'errors':len(result.errors),
        'skipped':[(str(t),reason) for t,reason in result.skipped],
        'status':'PASS' if passed else 'FAIL',
        'scope':scope,
        'packages':{d.metadata['Name']:d.version for d in importlib.metadata.distributions()},
    }
    (output/'manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2),encoding='utf-8')
    xml=ET.Element('testsuite',name='watch_dog.local',tests=str(result.testsRun),failures=str(len(result.failures)),errors=str(len(result.errors)),skipped=str(len(result.skipped)))
    for name,record in result.records.items():
        node=ET.SubElement(xml,'testcase',name=name)
        if record['state']!='success':
            ET.SubElement(node,record['state']).text=record['detail']
    ET.ElementTree(xml).write(output/'junit.xml',encoding='utf-8',xml_declaration=True)
    print(json.dumps({k:manifest[k] for k in ('status','tests_run','failures','errors','skipped')},ensure_ascii=False))
    if not passed:
        print((output/'tests.log').read_text(encoding='utf-8'))
    return manifest


def live(args):
    from tools.live_stack import DockerStack,EnvironmentBlocked
    from tests.integration.live_services import live_suite
    profiles=['baseline','current'] if args.profile=='all' else [args.profile]
    reports=[]
    for profile in profiles:
        output=args.output/profile
        output.mkdir(parents=True,exist_ok=True)
        stack=DockerStack(profile,output,args.docker_executable)
        report={'profile':profile,'tests_run':0,'failures':0,'errors':0,'skipped':[],'status':'BLOCKED'}
        try:
            print(f'Preparing isolated live profile {profile}: {stack.name}',flush=True)
            stack.start()
            report=run_tests(live_suite(stack),output,'Real isolated MySQL/Redis/Elasticsearch/ClickHouse protocol and lifecycle tests')
        except (EnvironmentBlocked,ImportError) as exc:
            report['reason']=stack.redact(exc)
            print(f'{profile}: BLOCKED: '+report['reason'],flush=True)
        except Exception as exc:
            report.update(status='FAIL',reason=stack.redact(f'{type(exc).__name__}: {exc}'))
        finally:
            try:
                evidence=stack.close()
            except Exception as exc:
                report.update(status='FAIL',cleanup_error=stack.redact(exc))
                evidence=stack.evidence
                evidence['cleanup']='failed'
            report['stack']=evidence
            (output/'manifest.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
            reports.append(report)
        if report['status']=='BLOCKED' and not stack.started and not stack.ports:
            break  # unavailable Docker/image: do not pretend the second profile ran.
    status='FAIL' if any(r['status']=='FAIL' for r in reports) else ('BLOCKED' if len(reports)!=len(profiles) or any(r['status']=='BLOCKED' for r in reports) else 'PASS')
    manifest={'status':status,'generated_at':datetime.now(timezone.utc).isoformat(),
        'scope':'Isolated live services; not production deployment or systemd',
        'tests_run':sum(r['tests_run'] for r in reports),'skipped':sum((r['skipped'] for r in reports),[]),'profiles':reports}
    (args.output/'manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({k:manifest[k] for k in ('status','tests_run','skipped')}))
    return {'PASS':0,'FAIL':1,'BLOCKED':2}[status]


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--suite',choices=('local','live','linux'),default='local')
    parser.add_argument('--profile',choices=('all','baseline','current'),default='all')
    parser.add_argument('--docker-executable',default='docker')
    parser.add_argument('--unit'); parser.add_argument('--config'); parser.add_argument('--journal')
    parser.add_argument('--output',type=Path)
    args=parser.parse_args()
    args.output=args.output or ROOT/'artifacts'/'verification'/args.suite
    args.output.mkdir(parents=True,exist_ok=True)
    if args.suite=='live': return live(args)
    if args.suite=='linux':
        from tools.systemd_smoke import evidence
        return evidence(args.unit,args.config,args.journal,args.output)
    suite=unittest.defaultTestLoader.discover(str(ROOT/'tests'),top_level_dir=str(ROOT))
    report=run_tests(suite,args.output,'Local unit/process/loopback HTTP/SQLite and mini-Django; NOT live services or systemd')
    return 0 if report['status']=='PASS' else 1


if __name__=='__main__': raise SystemExit(main())
