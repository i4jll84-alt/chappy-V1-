"""Start Codex for this checkout with explicit, session-only MCP settings."""

import argparse
import json
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOCAL_TOOLS = [
    "get_data_coverage",
    "get_market_snapshot",
    "get_orderbook",
    "get_supply_demand",
    "get_disclosures",
    "get_plan_status",
    "get_trade_history",
    "compare_strategies",
    "audit_backtest",
]
REMOTE_TOOLS = [
    "jquants___list_datasets",
    "jquants___get_dataset_schema",
    "jquants___analyze_equities",
    "jquants___get_equities_bars_daily",
]


def overrides(jquants=False):
    """Use explicit values only. Never import settings or secrets from the checkout."""
    settings = {
        "v1_stock.command": str(ROOT / ".venv/Scripts/python.exe"),
        "v1_stock.args": ["-I", "-B", "-X", "utf8", str(ROOT / "scripts/v1_stock_mcp.py")],
        "v1_stock.cwd": str(ROOT),
        "v1_stock.default_tools_approval_mode": "prompt",
        "v1_stock.enabled_tools": LOCAL_TOOLS,
        "jquants.url": "https://mcp.jquants.com/mcp",
        "jquants.enabled": jquants,
        "jquants.default_tools_approval_mode": "prompt",
        "jquants.enabled_tools": REMOTE_TOOLS,
    }
    args = []
    for key, value in settings.items():
        args.extend(["-c", f"mcp_servers.{key}=" + json.dumps(value, ensure_ascii=False)])
    return args


def main():
    parser = argparse.ArgumentParser(description="個別株V1用のCodexを起動します。")
    parser.add_argument("--jquants", action="store_true", help="J-QuantsのリモートMCPも有効化")
    args = parser.parse_args()
    if ROOT.anchor.startswith(("//", "\\\\")) or any(
        s.casefold() == "onedrive" or s.casefold().startswith("onedrive - ") for s in ROOT.parts
    ):
        parser.error("同期先や共有先を避け、ローカルV1で実行してください。")
    codex = shutil.which("codex.exe")
    if not codex or Path(codex).resolve().is_relative_to(ROOT):
        parser.error("V1の外にインストールされたCodexが必要です。")
    for rel in [".venv/Scripts/python.exe", "scripts/v1_stock_mcp.py"]:
        if not (ROOT / rel).is_file():
            parser.error(f"V1に {rel} が見つかりません。")
    return subprocess.call([codex, "-C", str(ROOT), *overrides(args.jquants)], cwd=ROOT)


if __name__ == "__main__":
    raise SystemExit(main())
