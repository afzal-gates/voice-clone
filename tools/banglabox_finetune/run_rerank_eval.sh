#!/bin/sh
# Baseline (installed rows, 1 take) vs re-ranked (3 takes), then both judges.
set -e
cd "$(dirname "$0")/../.."
export PYTHONIOENCODING=utf-8 HF_HOME="$PWD/models/huggingface"
PY=.venv/Scripts/python.exe
ROWS=models/banglabox_ft/grapheme_rows.pt
E=tools/banglabox_finetune/eval
$PY tools/banglabox_finetune/gen_eval.py $E/inst_b1 --rows $ROWS --best_of 1
$PY tools/banglabox_finetune/gen_eval.py $E/inst_b3 --rows $ROWS --best_of 3
$PY tools/banglabox_finetune/judge.py w2v $E/base $E/inst_b1 $E/inst_b3
$PY tools/banglabox_finetune/judge.py tug $E/base $E/inst_b1 $E/inst_b3
