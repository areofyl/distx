"""Load bundled adapters only when present in this package."""
from importlib import import_module

try:
	adapters = import_module('.adapters', __package__)
except ModuleNotFoundError as error:
	# Missing dependencies inside a selected adapter must still be reported.
	if error.name != __package__ + '.adapters':
		raise
	adapters = None
