"""Test-session settings. Runs before any `app` module is imported.

* `DB_NULL_POOL`: pytest-asyncio gives every test its own event loop; pooled asyncpg
  connections are bound to the loop that opened them, so the app engine must not pool.
* `ANTHROPIC_API_KEY=""`: tests never call the paid API; extraction uses the deterministic
  parser (the Claude path is tested with an injected fake client).
* `UPLOAD_DIR`: a throwaway directory, so test uploads never land in ./storage.
"""

from __future__ import annotations

import os
import tempfile

os.environ["DB_NULL_POOL"] = "true"
os.environ["ANTHROPIC_API_KEY"] = ""
os.environ["UPLOAD_DIR"] = tempfile.mkdtemp(prefix="veritas-test-uploads-")
