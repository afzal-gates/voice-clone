#!/bin/sh
# Installed ঢ row + v2 focused rows (ঘ খ ঠ): 1 take, then both judges vs inst_b1.
set -e
cd "$(dirname "$0")/../.."
export PYTHONIOENCODING=utf-8 HF_HOME="$PWD/models/huggingface"
PY=.venv/Scripts/python.exe
F=tools/banglabox_finetune
E=$F/eval
$PY - <<'PYEOF'
import torch
inst = torch.load("models/banglabox_ft/grapheme_rows.pt")
v2 = torch.load("tools/banglabox_finetune/rows_v2.pt")
rows = dict(inst["rows"]); rows.update(v2["rows"])
print("merged rows:", list(rows), "v2 val", v2["val_loss"], "base", v2["base_loss"], "step", v2["step"])
torch.save({"rows": rows, "source": "rows_v1 (ঢ) + rows_v2 focus (ঘ খ ঠ)"}, "tools/banglabox_finetune/rows_merged_v2.pt")
PYEOF
$PY $F/gen_eval.py $E/v2_b1 --rows $F/rows_merged_v2.pt --best_of 1
$PY $F/judge.py w2v $E/inst_b1 $E/v2_b1
$PY $F/judge.py tug $E/inst_b1 $E/v2_b1
