"""session-audit.py：保護模式、事件時間回查、卡號／連結參數／截斷 JSON 遮敏與規則使用觀察。"""
import importlib.util
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[2] / "scripts/local-analysis/session-audit.py"
SPEC = importlib.util.spec_from_file_location("w161_session_audit", SCRIPT)
audit = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(audit)
