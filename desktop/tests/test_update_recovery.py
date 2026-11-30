from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from spark_link import jobs
from spark_link.state import write_json
from spark_link.topology import default_topology

class UpdateRecoveryTests(unittest.TestCase):
    def test_studio_integration_follows_updater_before_rpc_refresh(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); config=root/'config'; config.mkdir()
            studio=root/'unsloth_studio/bin/unsloth'; studio.parent.mkdir(parents=True); studio.touch()
            guard=root/'runtime/llama-server-wrapper.json'; guard.parent.mkdir()
            guard.write_text('{"upstream_root":"/llama"}')
            guard.with_name('fastload_manager.py').touch()
            (guard.parent/'patches').mkdir(); (guard.parent/'patches/dfly2-b12827.patch').touch()
            calls=[]
            with patch.object(jobs,'CONFIG',config), patch.object(jobs,'STATE',root/'state'), patch.object(jobs,'GUARD',guard), patch.object(jobs,'STUDIO',studio), patch.object(jobs,'run',side_effect=lambda argv,**kw:calls.append([str(v) for v in argv])), patch.object(jobs.subprocess,'run',return_value=subprocess.CompletedProcess([],1)), patch('spark_link.recovery.make_snapshot',return_value={'test':True}), patch('spark_link.recovery.PENDING',root/'pending.json'):
                jobs.update_studio()
            update=next(i for i,c in enumerate(calls) if c[0]==str(studio))
            helper=next(i for i,c in enumerate(calls) if len(c)>1 and c[1].endswith('studio_dfly2.py'))
            refresh=next(i for i,c in enumerate(calls) if len(c)>2 and c[1].endswith('fastload_manager.py') and c[2]=='refresh')
            self.assertLess(update,helper); self.assertLess(helper,refresh)

    def test_failed_update_reconciles_every_worker_to_restored_source(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); config=root/'config'; config.mkdir()
            topology=default_topology(); topology['nodes'][1]['ssh']='worker2'
            write_json(config/'topology.json',topology)
            write_json(config/'cluster-runtime.json',{'peers':[{'id':'worker2'},{'id':'worker3'}]})
            studio=root/'unsloth_studio/bin/unsloth'; studio.parent.mkdir(parents=True); studio.touch()
            guard=root/'llama-server-wrapper.json'; guard.with_name('fastload_manager.py').touch()
            versions={'source':'old','worker2':'old','worker3':'old'}
            def run(argv,**kwargs):
                if argv[0]==studio: versions['source']='new'
                elif len(argv)>2 and str(argv[1]).endswith('fastload_manager.py') and argv[2]=='refresh':
                    versions['worker2']=versions['source']
            def restore(_snapshot): versions['source']='old'
            class Manager:
                def refresh(self,peer):
                    versions[peer['id']]=versions['source']
                    return type('Result',(),{'state':'current'})()
                def status(self,peer): return {'state':'current'}
            from spark_link import recovery, multi
            idle=[{'online':True,'model_active':False}]
            with patch.object(jobs,'CONFIG',config), patch.object(jobs,'STATE',root/'state'), patch.object(jobs,'GUARD',guard), patch.object(jobs,'STUDIO',studio), patch.object(jobs,'scan',return_value=idle), patch.object(jobs,'run',side_effect=run), patch.object(jobs.subprocess,'run',return_value=subprocess.CompletedProcess([],0)), patch.object(recovery,'make_snapshot',return_value={'test':True}), patch.object(recovery,'restore_snapshot',side_effect=restore), patch.object(multi,'manager_for',return_value=Manager()), patch.object(jobs,'wait_studio',side_effect=RuntimeError('unhealthy')):
                with self.assertRaisesRegex(RuntimeError,'unhealthy'): jobs.update_studio()
            self.assertEqual(versions,{'source':'old','worker2':'old','worker3':'old'})

    def test_updated_service_must_answer_before_snapshot_is_committed(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); config=root/'config'; config.mkdir()
            topology=default_topology(); topology['nodes'][1]['ssh']='worker2'
            write_json(config/'topology.json',topology)
            studio=root/'unsloth_studio/bin/unsloth'; studio.parent.mkdir(parents=True); studio.touch()
            guard=root/'llama-server-wrapper.json'
            idle=[{'online':True,'model_active':False}]
            from spark_link import recovery
            with patch.object(jobs,'CONFIG',config), patch.object(jobs,'STATE',root/'state'), patch.object(jobs,'GUARD',guard), patch.object(jobs,'STUDIO',studio), patch.object(jobs,'scan',return_value=idle), patch.object(jobs,'run'), patch.object(jobs.subprocess,'run',return_value=subprocess.CompletedProcess([],0)), patch.object(recovery,'make_snapshot',return_value={'test':True}), patch.object(recovery,'restore_snapshot') as restore, patch.object(jobs,'wait_studio',side_effect=RuntimeError('unhealthy')):
                with self.assertRaisesRegex(RuntimeError,'unhealthy'): jobs.update_studio()
                restore.assert_called_once_with({'test':True})

    def test_official_updater_failure_restarts_studio_and_watcher(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            config=root/'config'; config.mkdir()
            topology=default_topology(); topology['nodes'][1]['ssh']='worker2'
            write_json(config/'topology.json',topology)
            studio=root/'unsloth'; studio.touch()
            guard=root/'llama-server-wrapper.json'; guard.write_text('{"custom":true}')
            calls=[]
            def run(argv,**kwargs):
                calls.append([str(x) for x in argv])
                if argv[0]==studio: raise subprocess.CalledProcessError(1,argv)
            idle=[{'online':True,'model_active':False}]
            with patch.object(jobs,'CONFIG',config), patch.object(jobs,'STATE',root/'state'), patch.object(jobs,'GUARD',guard), patch.object(jobs,'STUDIO',studio), patch.object(jobs,'scan',return_value=idle), patch.object(jobs,'run',side_effect=run), patch.object(jobs.subprocess,'run',return_value=subprocess.CompletedProcess([],0)):
                with self.assertRaises(subprocess.CalledProcessError): jobs.update_studio()
            self.assertIn(['systemctl','--user','start','connect-dual-spark-studio.service'],calls)
            self.assertIn(['systemctl','--user','start','connect-dual-spark-refresh.path'],calls)
            self.assertEqual(guard.read_text(),'{"custom":true}')
