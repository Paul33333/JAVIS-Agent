"""Modules shipped verbatim into every sandbox (`sandbox_manager.cli_files_for_sandbox`):
there install.sh lays them beside the CLIs, where they are top-level modules
(`import context_compaction`). So they stay stdlib-only and import nothing from
this repository.

On the host they are `shared.<name>`, and importing this package also
registers them under their sandbox names: a CLI loaded on the host (the
`host` sub-agent mode, dra-mcp's helpers) then gets these very modules, as
configured by the host, instead of failing over to "no compaction / no
edit_file / no retries" (its ImportError fallbacks).
"""

import importlib
import sys

SANDBOX_NAMES = ("context_compaction", "file_editor", "model_retry")

for _name in SANDBOX_NAMES:
    sys.modules.setdefault(_name, importlib.import_module(f"{__name__}.{_name}"))
