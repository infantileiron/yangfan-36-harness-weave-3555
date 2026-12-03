"""测试环境：在导入 src 之前固定数据库、Redis 与产物目录。

业务规则测试不需要外部服务；端到端测试使用临时 SQLite 与 TestClient，
worker 计算在测试进程内直接调用 claim/execute 完成。
"""
import os
import sys
import tempfile
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

_TMP = Path(tempfile.mkdtemp(prefix="weave-outage-test-"))
os.environ.setdefault("DATABASE_URL", f"sqlite:///{_TMP / 'test.db'}")
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6399/0")
os.environ.setdefault("JWT_SECRET", "unit-test-secret")
os.environ.setdefault("JWT_ISSUER", "unit-test-issuer")
os.environ.setdefault("ARTIFACTS_DIR", str(_TMP / "artifacts"))
os.environ.setdefault("SEED_DEMO", "false")

Path(os.environ["ARTIFACTS_DIR"]).mkdir(parents=True, exist_ok=True)
