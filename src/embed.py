"""Package the client and SSH receiver for python3 -I -c without project imports."""
import base64
import json
import sys
import zlib
from pathlib import Path

# Keep modules in separate namespaces and preserve filenames in tracebacks.
BOOTSTRAP = """import importlib.util, sys, types
sys.modules['distx'] = types.ModuleType('distx')
sys.modules['distx'].__path__ = []

def load(name, source):
	spec = importlib.util.spec_from_loader('distx.' + name, loader=None)
	module = importlib.util.module_from_spec(spec)
	sys.modules[module.__name__] = module
	exec(compile(source, name + '.py', 'exec'), module.__dict__)
	return module
"""

def load_source(name):
	path = 'adapters/__init__.py' if name == 'adapters' else name + '.py'
	source = (Path(__file__).parent / path).read_text(encoding='utf-8')
	return f'load({name!r}, {source!r})'

def main():
	modules = ['products', 'storage', 'transfer', 'changes', 'messages']
	enabled = sys.argv[1] == '1' if len(sys.argv) > 1 else Path(__file__).with_name('adapters').is_dir()
	if enabled:
		modules.append('adapters')
	modules.append('hooks')
	common = BOOTSTRAP + ''.join(load_source(name) + '\n' for name in modules)
	worker = ('cas', 'tree', 'command', 'outputs', 'receiver')
	receiver = common + '\n'.join(load_source(name) for name in worker) + '.main()\n'
	client = common + load_source('artifacts') + '\n' + load_source('sync') + f'.main({receiver!r})\n'
	# The client includes both helpers in a single python -c argument.
	# Keep it below the 128 KiB per-argument limit on 4 KiB Linux pages.
	packed = base64.b64encode(zlib.compress(client.encode()))
	print(json.dumps(f'import base64,zlib;exec(zlib.decompress(base64.b64decode({packed!r})))'))

if __name__ == '__main__':
	main()
