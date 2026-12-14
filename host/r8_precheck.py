"""在受控环境中用 r3 引擎本身零输出干跑：load_inputs → build_delivery_ir → DeliveryIR schema 校验。不写任何文件。
usage: r8_precheck.py <package 根> <case-id> <frozen07 目录> <TEXT-PASS> <profile>"""
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True
pkg = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(pkg))
try:
    from client_delivery.input_gate import load_inputs
    from client_delivery.delivery_ir import build_delivery_ir
    from client_delivery.semantic_inventory import require_source_inventory
    from jsonschema import Draft202012Validator
    inputs = load_inputs(case_id=sys.argv[2], frozen07_dir=sys.argv[3], text_pass_receipt=sys.argv[4], delivery_profile=sys.argv[5])
    ir = build_delivery_ir(inputs, pkg)
    schema = json.loads((pkg.parent / "references" / "contracts" / "delivery-ir-v1.schema.json").read_text(encoding="utf-8"))
    errs = sorted(Draft202012Validator(schema).iter_errors(ir), key=lambda e: list(e.path))
    if errs:
        raise ValueError(f"DeliveryIR 合同失败:{'/'.join(map(str, errs[0].path)) or '$'}:{errs[0].message}")
    print(json.dumps({"status": "PASS", "slides": len(ir["slides"]), "source_items": len(require_source_inventory(ir)),
                      "roles": [s["role"] for s in ir["slides"]]}, ensure_ascii=False))
except Exception as e:  # noqa: BLE001
    print(json.dumps({"status": "FAIL", "error": f"{type(e).__name__}: {e}"}, ensure_ascii=False))
    sys.exit(3)
