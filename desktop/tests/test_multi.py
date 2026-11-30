import unittest
from unittest.mock import patch
from spark_link import multi
from spark_link.multi import model_command

class MultiTests(unittest.TestCase):
    def test_explicit_draft_selection_preserved_with_all_aliases(self):
        endpoints=['10.100.32.2:50053','10.100.34.2:50053']
        for flag in ('--spec-draft-device','--device-draft','-devd'):
            for args in ([flag,'RPC1'],[flag+'=RPC1']):
                with self.subTest(args=args):
                    command=model_command('/binary',args,endpoints)
                    self.assertEqual(command[command.index('--spec-draft-device')+1],'RPC1')

    def test_unavailable_explicit_draft_device_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError,'draft device'):
            model_command('/binary',['--device-draft','RPC1'],['10.100.32.2:50053'])
        with self.assertRaisesRegex(RuntimeError,'draft device'):
            model_command('/binary',['-devd','CUDA0'],['10.100.32.2:50053'],mode='second')

    def test_worker_loss_cannot_reassign_rpc0_to_another_endpoint(self):
        peers=[{'rpc':'10.100.32.2:50053'},{'rpc':'10.100.34.2:50053'}]
        with patch.object(multi.sys,'argv',['wrapper','-devd','RPC0']), \
             patch.object(multi.sys,'path',list(multi.sys.path)), \
             patch.object(multi,'read_json',return_value={'peers':peers}), \
             patch.object(multi,'reachable',side_effect=lambda peer:peer is peers[1]), \
             patch.object(multi.importlib,'import_module',side_effect=ImportError), \
             patch.object(multi,'manager_for') as manager:
            with self.assertRaisesRegex(RuntimeError,'draft device'):
                multi.main()
            manager.assert_not_called()

    def test_none_and_absent_keep_llama_cpp_semantics(self):
        endpoints=['10.100.32.2:50053','10.100.34.2:50053']
        command=model_command('/binary',['-devd','none'],endpoints)
        self.assertEqual(command[command.index('--spec-draft-device')+1],'none')
        self.assertNotIn('--spec-draft-device',model_command('/binary',[],endpoints))
        single=model_command('/binary',[],[])
        self.assertEqual(single[single.index('--spec-draft-device')+1],'CUDA0')

    def test_two_available_workers_create_three_devices(self):
        command = model_command('/binary', ['-m', '/model.gguf', '--rpc', '192.168.1.2:1', '-c', '1048576'], ['10.100.32.2:50053', '10.100.34.2:50053'])
        self.assertEqual(command[command.index('--device')+1], 'CUDA0,RPC0,RPC1')
        self.assertNotIn('192.168.1.2:1', command)
        self.assertEqual(command[command.index('-c')+1], '1048576')
    def test_detached_third_uses_two_node_q8_split(self):
        command = model_command('/binary', ['-m', '/DeepSeek-V4-Flash-Vision-Exp-UD-Q8_K_XL-00001-of-00005.gguf'], ['10.100.32.2:50053'])
        self.assertEqual(command[command.index('--tensor-split')+1], '43,57')
        self.assertEqual(command[command.index('--rpc')+1], '10.100.32.2:50053')
