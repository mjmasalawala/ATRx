"""high_volatility.html's live risk line (riskCheck) must agree with the
rule-break check in api hv-position-open. The page's own JavaScript is run
with node (skipped if node isn't installed)."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

HTML = (ROOT / "high_volatility.html").read_text(encoding="utf-8")
SETTINGS = {"capital": 200000, "risk_pct": 0.25, "cost_pct": 0.2}


def run(side, price, qty, stop, size_mult=1):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    js = HTML[HTML.index("/* RISK_LINE_START"):HTML.index("/* RISK_LINE_END */")]
    call = f"console.log(JSON.stringify(riskCheck({side!r}, {price}, {qty}, {stop}, {json.dumps(SETTINGS)}, {size_mult})))"
    out = subprocess.run([node, "-e", js + "\n" + call], capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def server_flags(side, price, qty, stop, size_mult=1):
    """The same arithmetic as api/index.py hv_position_open."""
    one_r = SETTINGS["capital"] * SETTINGS["risk_pct"] / 100 * size_mult
    per_share = (price - stop) if side == "long" else (stop - price)
    risk = round(max(per_share, 0) * qty + price * qty * SETTINGS["cost_pct"] / 100, 2)
    return risk, risk > one_r * 1.1


def test_motilalofs_fill_that_broke_the_rule_by_two_paise():
    r = run("short", 1248.4, 71, 1253.65)
    assert r["risk"] == 550.02 and r["over"] is True and r["oneR"] == 500
    assert (r["risk"], r["over"]) == server_flags("short", 1248.4, 71, 1253.65)
    assert run("short", 1248.4, r["maxQty"], 1253.65)["risk"] <= 500


def test_the_suggested_price_was_within_one_r():
    r = run("short", 1249.2, 71, 1253.65)
    assert r["over"] is False and abs(r["risk"] - 493.34) < 0.1


@pytest.mark.parametrize("side,price,qty,stop,mult", [
    ("long", 590.05, 100, 588.2, 1), ("long", 590.05, 300, 588.2, 1), ("short", 14143, 6, 14192.1, 1),
    ("long", 1025, 17, 1019, 0.5), ("long", 1025, 60, 1019, 0.5),
])
def test_page_agrees_with_the_server(side, price, qty, stop, mult):
    r = run(side, price, qty, stop, mult)
    assert (r["risk"], r["over"]) == server_flags(side, price, qty, stop, mult)


def test_stop_on_the_wrong_side_is_reported():
    assert run("long", 100, 10, 101)["wrongSide"] is True
    assert run("short", 100, 10, 99)["wrongSide"] is True


def test_server_check_is_still_what_this_mirrors():
    src = (ROOT / "api" / "index.py").read_text(encoding="utf-8")
    assert "if risk_amount > one_r * 1.1:" in src
    assert "round(max(per_share, 0) * qty + price * qty * cfg.cost_pct / 100, 2)" in src


def test_both_log_forms_show_the_risk_line():
    assert HTML.count('data-f="risk"') == 2 and "updateRiskLine(cardEl)" in HTML
