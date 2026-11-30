import unittest
from unittest.mock import patch
from spark_link.model_policy import matched_policy, planned_command
from spark_link.multi import model_command

class PolicyTests(unittest.TestCase):
    def policy(self):
        return {'repo':'owner/model-GGUF','files':['Q8_0/Model-Q8_0.gguf'],'weights_gib':150,'kv_gib':27,'context':1048576,'dtype':'f16','percents':{'head':43,'worker2':57},'head_reserve':24,'worker_reserve':8,'auto_topology':True}
    def test_policy_matches_exact_repo_and_variant_only(self):
        path='/home/u/.cache/huggingface/hub/models--owner--model-GGUF/snapshots/abc/Q8_0/Model-Q8_0.gguf'
        self.assertIsNotNone(matched_policy([self.policy()],['-m',path]))
        self.assertIsNone(matched_policy([self.policy()],['-m',path.replace('owner--','other--')]))
        self.assertIsNone(matched_policy([self.policy()],['-m',path.replace('Q8_0.gguf','Q4_0.gguf')]))
    def test_saved_percentages_replace_stale_split_and_preserve_context(self):
        nodes=[{'id':'head','available_gib':115},{'id':'worker2','available_gib':116,'rpc':'10.100.32.2:50053'}]
        command=planned_command(['/binary','-m','/model.gguf','--rpc','192.168.1.2:1','--tensor-split','1,1','-c','8192'],self.policy(),nodes)
        self.assertNotIn('192.168.1.2:1',command)
        self.assertEqual(command[command.index('--tensor-split')+1],'43,57')
        self.assertEqual(command[command.index('-c')+1],'1048576')
    def test_context_specific_policy_leaves_other_contexts_and_kv_types_alone(self):
        policy = {**self.policy(), 'match_context': 1048576}
        args = ['-m', '/cache/models--owner--model-GGUF/snapshots/abc/Q8_0/Model-Q8_0.gguf']
        with patch.dict('os.environ', {}, clear=True):
            self.assertIs(matched_policy([policy], args + ['-c', '1048576']), policy)
            self.assertIsNone(matched_policy([policy], args + ['-c', '8192']))
            self.assertIsNone(matched_policy([policy], args + ['-c', '1048576', '-ctk', 'q8_0']))
    def test_topology_change_recalculates_with_primary_reserve(self):
        nodes=[{'id':'head','available_gib':115},{'id':'worker2','available_gib':116,'rpc':'10.100.32.2:50053'},{'id':'worker3','available_gib':116,'rpc':'10.100.34.2:50053'}]
        command=planned_command(['/binary','-m','/model.gguf'],self.policy(),nodes)
        split=list(map(float,command[command.index('--tensor-split')+1].split(',')))
        self.assertLess(split[0],split[1])
        self.assertAlmostEqual(sum(split),100,places=4)
    def test_capacity_failure_stops_before_model_execution(self):
        with self.assertRaisesRegex(RuntimeError,'memory'):
            planned_command(['/binary'],self.policy(),[{'id':'head','available_gib':10},{'id':'worker2','available_gib':10,'rpc':'10.100.32.2:50053'}])

    def test_chain_keeps_explicit_draft_device_for_all_aliases(self):
        endpoints=['10.100.32.2:50053','10.100.34.2:50053']
        nodes=[{'id':'head','available_gib':115},{'id':'worker2','available_gib':116,'rpc':endpoints[0]},{'id':'worker3','available_gib':116,'rpc':endpoints[1]}]
        for flag in ('--spec-draft-device','--device-draft','-devd'):
            with self.subTest(flag=flag):
                command=model_command('/binary',['-m','/model.gguf',flag,'RPC1'],endpoints)
                result=planned_command(command,self.policy(),nodes)
                self.assertEqual(result[result.index('--spec-draft-device')+1],'RPC1')

    def test_policy_rejects_unavailable_draft_and_preserves_none(self):
        nodes=[{'id':'head','available_gib':115},{'id':'worker2','available_gib':116,'rpc':'10.100.32.2:50053'}]
        with self.assertRaisesRegex(RuntimeError,'draft device'):
            planned_command(['/binary','-devd','RPC1'],self.policy(),nodes)
        result=planned_command(['/binary','--device-draft=none'],self.policy(),nodes)
        self.assertEqual(result[result.index('--spec-draft-device')+1],'none')

    def test_policy_does_not_silently_reassign_renumbered_rpc(self):
        endpoints=['10.100.32.2:50053','10.100.34.2:50053']
        nodes=[{'id':'head','available_gib':115},{'id':'worker2','available_gib':116,'rpc':endpoints[0]},{'id':'worker3','available_gib':116,'rpc':endpoints[1]}]
        policy={**self.policy(),'weights_gib':20,'kv_gib':2,'percents':{'head':33,'worker2':0,'worker3':67}}
        command=model_command('/binary',['-devd','RPC0'],endpoints)
        with self.assertRaisesRegex(RuntimeError,'draft device'):
            planned_command(command,policy,nodes)
