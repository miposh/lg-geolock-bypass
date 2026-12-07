import contextlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
import lg_region as app


class ConsoleTests(unittest.TestCase):
    def test_validation(self):
        for value in ('-1', '65536', '1;reboot', '1.0', ''):
            with self.assertRaises(ValueError):
                app.area_code(value)
        self.assertEqual(app.area_code('65535'), 65535)
        self.assertEqual(app.decode(22282), dict(continentIdx=10, languageCountry=14, hwSettingGroup=5))

    def test_write_cancel_restore_and_foreign_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            console = app.Console(SimpleNamespace(data=Path(directory), host='192.0.2.1', port=9922))
            state = {'area':3122}
            writes = []
            def rpc(action, **kwargs):
                if action == 'read':
                    return dict(state)
                if action == 'set':
                    self.assertEqual(state['area'], kwargs['expected'])
                    state['area'] = kwargs['target']
                    writes.append(kwargs)
                    return {'area':state['area']}
                return {'mock':True}
            console.rpc = rpc
            with contextlib.redirect_stdout(io.StringIO()):
                with patch('builtins.input', return_value='cancel'):
                    console.change(22282)
                self.assertEqual(writes, [])
                with patch('builtins.input', return_value='WRITE 3122 22282'):
                    console.change(22282)
                self.assertEqual(state['area'], 22282)
                backups = [json.loads(p.read_text()) for p in Path(directory).glob('backup-*.json')]
                self.assertTrue(all(b['area'] == 3122 for b in backups))
                with self.assertRaises(ValueError):
                    console.change(3122, restore={'tv':'other'})
                with patch('builtins.input', return_value='WRITE 22282 3122'):
                    console.change(3122, restore=backups[0])
                self.assertEqual(state['area'], 3122)
                self.assertFalse((Path(directory) / 'write.lock').exists())

    @unittest.skipUnless(shutil.which('node'), 'Node.js required for Luna mock tests')
    def test_remote_luna_responses(self):
        # Execute the shipped JS unchanged with a mocked module loader and Luna transport.
        for mode, expected_status in [('read',0), ('set',0), ('stale',1), ('denied',1), ('mismatch',1), ('invalid',1)]:
            request = {'action':'read' if mode in ('read','invalid') else 'set', 'expected':3122, 'target':22282}
            harness = r'''
var vm = require('vm'), EventEmitter = require('events');
var mode = MODE, value = mode === 'stale' ? 100 : 3122;
function Handle() {}
Handle.prototype.call = function(url, data) {
  var emitter = new EventEmitter();
  setImmediate(function() {
    var result = {returnValue:true};
    if (/setData$/.test(url)) {
      if (mode === 'denied') result = {returnValue:false,errorText:'denied'};
      else if (mode !== 'mismatch') value = Number(JSON.parse(data).dbgroups[0].items.contiArea2All);
    } else result.dbgroups = [{items:{contiArea2All:mode === 'invalid' ? 'bad' : String(value)}}];
    emitter.emit('response', {payload:function(){ return JSON.stringify(result); }});
  });
  return emitter;
};
function fakeRequire(name) {
  if (name === 'module') return {_load:function(){}};
  if (name === 'palmbus') return {Handle:Handle};
  throw new Error(name);
}
vm.runInNewContext(SOURCE, {require:fakeRequire, console:console, process:process,
  setTimeout:setTimeout, clearTimeout:clearTimeout});
'''
            source = app.REMOTE.replace('REQUEST', json.dumps(request))
            harness = harness.replace('MODE', json.dumps(mode)).replace('SOURCE', json.dumps(source))
            result = subprocess.run(['node','-e',harness], capture_output=True, text=True, timeout=12)
            self.assertEqual(result.returncode, expected_status, (mode, result.stdout, result.stderr))
            self.assertIn('LGRC_JSON=', result.stdout)


if __name__ == '__main__':
    unittest.main()
