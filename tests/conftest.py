import os
import tempfile

# Point the app at a throwaway data dir BEFORE anything imports alexacart.config,
# so tests can never touch the real (Dropbox-synced) database or auth files.
_tmp = tempfile.mkdtemp(prefix="alexacart-test-")
os.environ["DATA_DIR"] = _tmp
os.environ["LOCAL_DATA_DIR"] = _tmp
