#!/usr/bin/env bash
# Read job-local prepared inputs, then produce the OpenROAD flow artifacts.
set -euo pipefail
fail() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

[[ $# == 7 ]] || fail 'Use cc_script/run.sh to schedule these jobs.'
platform="$1"; design="$2"; input_relative="$3"
export STD_CELL_TIER="$4"
export OUTER_ITERATIONS="$5"
solution_id="$6"; variant="$7"
[[ "$platform" =~ ^[A-Za-z0-9_-]+$ && "$design" =~ ^[A-Za-z0-9_-]+$ ]] || fail 'Invalid platform or case.'
[[ "$STD_CELL_TIER" == bottom || "$STD_CELL_TIER" == upper ]] || fail 'Invalid standard-cell tier.'
[[ "$OUTER_ITERATIONS" =~ ^[1-9][0-9]*$ ]] || fail 'Invalid outer iteration count.'
[[ "$solution_id" =~ ^s[0-9]+$ && "$variant" =~ ^[A-Za-z0-9_]+$ ]] || fail 'Invalid solution or variant.'

repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$repo"
input_dir="$(realpath -e -- "$input_relative")"
[[ "$input_dir" == "$repo/.cc_inputs" ]] || fail 'Invalid local input directory.'
result_dir="$repo/results/$platform/$design/$variant"
report_dir="$repo/reports/$platform/$design/$variant"
seed_files=(1_synth.sdc 2_2_floorplan_io.def 2_2_floorplan_io.v)

setup_environment() {
  export ORFS_DIR=/ORFS-Research
  export OPENROAD_EXE="$ORFS_DIR/tools/install/OpenROAD/bin/openroad"
  export YOSYS_EXE="$ORFS_DIR/tools/install/yosys/bin/yosys"
  export STA_EXE="$ORFS_DIR/tools/install/OpenROAD/bin/sta"
  export PATH="$ORFS_DIR/tools/install/OpenROAD/bin:$ORFS_DIR/tools/install/yosys/bin:$PATH"
  export PYTHON_EXE="$(command -v python3)"
  source ./env.sh
  printf '[cc] checking OpenROAD runtime\n'
  "$OPENROAD_EXE" -version
}

prepare_design() {
  local partition="$input_dir/solutions/$solution_id/partition.txt"
  if [[ -s "$partition" ]]; then
    unset MACRO_PARTITION_FILE
  else
    partition="$input_dir/solutions/$solution_id/macro_partition.txt"
    export MACRO_PARTITION_FILE="$partition"
  fi
  [[ -s "$partition" ]] || fail "Missing partition: $partition"
  local seed="$input_dir/preparation/results" file tree
  for file in "${seed_files[@]}"; do
    [[ -s "$seed/$file" ]] || fail "Missing prepared seed: $seed/$file"
  done
  for tree in results logs objects reports; do
    [[ ! -e "$repo/$tree/$platform/$design/$variant" ]] || fail "Variant already exists: $tree/$platform/$design/$variant"
  done
  mkdir -p "$(dirname "$result_dir")"
  mkdir "$result_dir"
  for file in "${seed_files[@]}"; do cp -- "$seed/$file" "$result_dir/$file"; done
  cp -- "$partition" "$result_dir/partition.txt"
}

setup_environment
prepare_design
export PIN3D_VIEW_IMPL=tcl
export SKIP_2D_PART=1
unset START_FROM REUSE_2DPART_FROM_VARIANT
printf '[cc] solution=%s variant=%s partition=%s\n' "$solution_id" "$variant" "$result_dir/partition.txt"
bash test/openroad/ORD_3D_NEW_FLOW.sh "$platform" "$variant" openroad "$design"
if [[ "${STOP_AFTER:-}" == ord-legalize-bottom ]]; then
  "$PYTHON_EXE" util/extract_eval_metrics.py --openroad-stage placement \
    --openroad-log-dir "$repo/logs/$platform/$design/$variant" \
    --openroad-report-dir "$report_dir" --openroad-result-dir "$result_dir"
fi
[[ -s "$report_dir/openroad_eval.json" ]] || fail 'Flow returned without its OpenROAD metrics JSON.'
