import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

# BD temporal: los tests nunca tocan state.db ni demo_data/.
os.environ["KINGSTAR_DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="ks-test-"), "test.db")
os.environ.pop("KINGSTAR_DEMO", None)
