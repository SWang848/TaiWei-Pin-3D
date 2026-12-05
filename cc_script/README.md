# Run ready partition results on CC

The partition preparation is an input to this workflow. Submission queues only
the parallel 3D evaluation jobs.

## 1. Have the input ready

For `bp_be`, the existing input folder must contain:

```text
partition_experiments/nangate45_3D/bp_be/
  preparation/<seed-id>/
    seed_info.json
    results/
      1_synth.sdc
      2_2_floorplan_io.def
      2_2_floorplan_io.v
      2_2_floorplan_io.odb
  sa/
    candidates.json
    solutions/s0000/macro_partition.txt
    solutions/s0000/solution.json
```

The [SA generator](../generate_sa_macro_partitions.py) prepares this layout
from a 2D design config and retains the seed:

```bash
source env.sh
python3 generate_sa_macro_partitions.py designs/nangate45_3D/bp_be/config2d.mk --no-plot
```

The [Place-MoL generator](../generate_placemol_macro_partitions.py) writes
macro-only assignments under `placemol/`. The
[TritonPart sweep](../generate_tritonpart_partitions.py) writes full assignments
as `triton/solutions/sNNNN/partition.txt`. Submission uses the seed reference
in `candidates.json` for SA and Place-MoL and in `sweep.json` for TritonPart.
Each worker copies the matching SDC, DEF, and Verilog to node-local storage.
Existing solution IDs are preserved, including gaps in their numbering.

## 2. Set paths once

Edit [config.sh](config.sh) with your fixed CC paths: `CC_BASE`, `TAIWEI_BASE`,
`ORFS_BASE` and `CC_IMAGE`. `CC_INPUT_ROOT` defaults to
`$TAIWEI_BASE/partition_experiments`. Submission reads
`$CC_INPUT_ROOT/<platform>/<case>/<method>/`. `CC_OUTPUT_ROOT` defaults to `$SCRATCH/taiwei`
and must stay below `$SCRATCH`; saved outputs are not written into the repository.
Leave `CC_ACCOUNT` empty to use Slurm's default
allocation, or set it if the cluster requires an explicit project.
CPU, memory, time, platform and tier settings are in the same file.

## 3. Run from the repository on CC

```bash
# Evaluate the ready bp_be partitions, with at most four concurrent jobs.
bash cc_script/run.sh bp_be 4

# Evaluate Place-MoL assignments.
bash cc_script/run.sh bp_fe 4 --method placemol

# Evaluate TritonPart assignments.
bash cc_script/run.sh bp_be 4 --method triton

# Evaluate TritonPart assignments through legalization, before CTS.
bash cc_script/run.sh bp_be 4 --method triton --placement-only

# Check the ready inputs and preview without submitting.
bash cc_script/run.sh bp_be 4 --dry-run
```

`--method` defaults to `sa`. The entry script resolves its own location, so it also works when launched by
absolute path from another directory. Invalid settings and missing prepared inputs
are rejected before a run directory is created or jobs are submitted.

One Slurm array is submitted. Each task uses a prepared partition and the existing
2D seed, starting the 3D OpenROAD flow without the 2D synthesis/partitioning
bootstrap. The existing SIF is reused. Defaults are 8 CPUs, 16 GiB memory, and
a 4-hour time limit per candidate. The `bp_be` pilot measured the following:

| Solution | Elapsed | Peak memory | CPU efficiency with 8 cores |
| --- | --- | --- | --- |
| s0000 | 1:11:20 | 10.17 GiB | 74.73% |
| s0001 | 1:08:33 | 9.54 GiB | 73.25% |

Remeasure for other designs. Six cores is a useful next scaling experiment;
the pilot measured eight cores, so its runtime does not establish six-core performance.

For a pilot with only the first two solution IDs, preview and then submit:

```bash
bash cc_script/run.sh bp_be 2 --limit 2 --dry-run
bash cc_script/run.sh bp_be 2 --limit 2
```

The positional `2` caps concurrency; `--limit 2` limits the total number of
partitions selected in solution-ID order. Without `--limit`, every prepared
partition is queued. The preview prints the selected IDs and `--array=0-1%2`.
Slurm schedules the two tasks independently, so they may start at different times.
Each task uses the CPU, memory and time settings in [config.sh](config.sh).

For a placement-only preview, add `--placement-only` to the dry run:

```bash
bash cc_script/run.sh bp_be 4 --method triton --placement-only --dry-run
```

This mode uses the same prepared seed, solution IDs, and Slurm array. Each task
finishes `ord-legalize-upper` followed by `ord-legalize-bottom`. The submission
metadata records the stop stage.

Run submission from the host shell on an allocated compute node, outside
Apptainer, with a Python module loaded. The batch jobs launch Apptainer themselves.
Set `CC_ACCOUNT` in [config.sh](config.sh) to your verified Slurm account.

After both tasks finish, inspect each task's efficiency and the array's accounting:

```bash
seff ARRAY_JOB_ID_0
seff ARRAY_JOB_ID_1
sacct -j ARRAY_JOB_ID --format=JobID,State,ExitCode,Elapsed,AllocCPUS,TotalCPU,ReqMem,MaxRSS
```

Keep step rows in the accounting output: peak memory often appears on `.batch`.
Check Slurm's final state and each solution's `openroad_eval.json`.
Two successful candidates check the pilot paths, not every
design or partition. Use completed-job elapsed time and peak memory with some
headroom for the next request; timeouts and out-of-memory failures give lower
bounds. CPU efficiency helps identify over-allocation; compare another CPU count
before scaling out because some flow stages are serial. Two partitions provide
an initial estimate; other partitions may need more resources.

## Saved results

Submission prints the scratch run directory and array ID. Each run contains
only `logs/` and `results/`:

```text
$SCRATCH/taiwei/
  RUN_ID/
    logs/
      submission.json
      solutions.txt
      partition-ARRAY_JOB_ID_0.out
      partition-ARRAY_JOB_ID_1.out
    results/
      s0000/
        openroad_eval.json
        output.tar
      s0001/
        openroad_eval.json
        output.tar
```

Jobs copy the shared prepared seed and their selected partition directly from
the existing input folders when they start. There is no intermediate input archive.
Keep prepared inputs unchanged while jobs are queued or running.
The solution list under `logs/` maps array indices to the original solution IDs.
Submission metadata records the input directory, those IDs, optional source keys
and costs, the array ID, and requested resources.

`solution.json` is optional; when present its source key and cost are recorded.
Each partition has one flat result directory. Automatic requeue is disabled;
retry failed candidates through a new submission so saved results stay intact.
The scheduler log records the workspace and final state, exit code, and any
interruption signal; there is no separate status file.

The full flow log is stored once as `run.log` inside `output.tar`, alongside the
reports and stage logs. Generated design files under `results/` and intermediate
files under `objects/` are excluded from the archive to reduce storage and transfer
size. Final metrics are also saved separately as `openroad_eval.json`.
Placement-only jobs return the same two files. In their JSON, `_meta.stage` is
`placement`, and `detailedplace__` metrics report legalized HPWL, setup WNS and
TNS, actual worst setup slack, estimated power, and available endpoint counts
and design area. The archive contains the placement reports and logs.

To inspect the flow log on an allocated compute node:

```bash
tar -xOf results/s0000/output.tar run.log
```

```bash
squeue --array --jobs=ARRAY_JOB_ID
```

Each job stages the runtime files, installed tools, seed and its selected partition
into `$SLURM_TMPDIR`. Synthesis is already complete. Backend stages and reports
use local temporary storage. At exit, the job archives its
outputs and saves them and the metrics to the run directory under `$SCRATCH/taiwei`.
The staged ORFS tree includes `tools/install`, `dependencies/lib`, and
`dependencies/lib64` when present. These matching shared libraries are required
by OpenROAD; the container checks `openroad -version` before starting the flow.
Keep the shared source and installed tools fixed while comparing one array's jobs.
Scratch is temporary storage; copy important completed results to project storage
for long-term retention.

A warning five minutes before the time limit triggers an attempt to save partial
outputs. Node failure, SIGKILL or unavailable shared storage can prevent recovery.
The implementation in `lib/` handles staging, execution and copy-back.

## Summarize PPA

For placement-only runs, the copied `openroad_eval.json` files are sufficient to
create `partition_placement.csv`. Its wirelength column is `placement_hpwl`
in micrometers. Slack uses the timing report's units, which are nanoseconds for
Nangate45. Power is in watts.

```bash
python3 summarize_partitions.py cc_results/RUN_ID --stage placement
```

For full runs, extract the result archives and run the standard-library-only
[summarize_partitions.py](../summarize_partitions.py) from the repository root:

```bash
python3 summarize_partitions.py cc_results/20261107T012451Z_dw7hy6ps
```

The default output is `partition_ppa.csv` inside the input directory. To choose
another output path:

```bash
python3 summarize_partitions.py cc_results/20261107T012451Z_dw7hy6ps -o partition_ppa.csv
```

The input can also be the run's `results/` directory or one `sNNNN/` partition
directory. Each CSV row represents one partition, sorted by its original numeric
index (`s0048` becomes `idx=48`; gaps are preserved). The columns are:

| Column | Meaning / unit |
| --- | --- |
| `idx` | Numeric partition index from the `sNNNN` folder name |
| `after_routing_wirelength` | Final detailed-route wirelength, micrometers |
| `tns` | Final setup total negative slack, nanoseconds |
| `wns` | Final setup worst negative slack, nanoseconds |
| `power` | Final estimated total power, watts |
| `cost` | Sum of absolute metric-to-baseline ratios; lower is better; blank without a baseline |

To calculate composite PPA cost, supply the original proxy-selected partition's
metrics as one fixed baseline in `[routed wirelength, tns, wns, power]` order
(units: micrometers, nanoseconds, nanoseconds, watts):

```bash
python3 summarize_partitions.py cc_results/20261107T012451Z_dw7hy6ps \
  --baseline 100000 -10 -0.2 0.15
```

Every baseline value must be finite and nonzero. Each candidate's cost is
`sum(abs(metric) / abs(reference))` over the four PPA metrics, with equal weight
for all four ratios. Smaller magnitudes are better, including for timing values.
The baseline partition has cost 4. The same reference values apply to every row,
so adding or removing candidates does not change other candidates' costs.
Without `--baseline`, the program skips cost calculation and leaves the `cost`
column blank. Incomplete rows also have blank cost when a baseline is supplied.

Timing and power come from `openroad_eval.json`, with missing values filled from
`final_summary.txt` or `6_finish.rpt`. Wirelength comes from `final_summary.txt`,
or the sum of per-net `drt:` lengths in `6_wire_length.rpt` when needed. Placement
HPWL and intermediate routing iterations are not used. The program reads the
files inside each partition folder, ignoring old container paths in JSON metadata.

Failed or incomplete partitions retain their row with blank missing measurements
and a warning on stderr; a genuine measured zero remains zero. Multiple report
variants inside one partition are rejected to avoid mixing different runs.

## Plot partition quality

Use [plot_partitions.py](../plot_partitions.py) to plot all solutions with cut
size on the x axis, area imbalance on the y axis, and the CSV's composite PPA
`cost` as the point color by default. Install its plotting dependency in your Python environment:

```bash
python3 -m pip install matplotlib
cp partition_experiments/nangate45_3D/bp_be/sa/candidates.json \
  cc_results/20261107T012451Z_dw7hy6ps/candidates.json
python3 plot_partitions.py cc_results/20261107T012451Z_dw7hy6ps
```

The only positional input is a directory containing both `candidates.json` and
`partition_ppa.csv`. Use the same candidate file that produced the evaluated
partitions; the plot no longer needs exported solution folders.
The default output is `partition_cost.png` in that directory, at 300 dpi. Use
`-o figure.pdf` or `-o figure.svg` for vector output, or `-o figure.png` to choose
another PNG path.

For TNS colors and rankings, add `--metric tns`:

```bash
python3 plot_partitions.py \
  cc_results/20261107T012451Z_dw7hy6ps --metric tns
```

This saves `partition_tns.png` beside the CSV. Use `--metric wns` for WNS instead.

Routed wirelength and power use `--metric rwl` and `--metric power`:

```bash
python3 plot_partitions.py \
  cc_results/20261107T012451Z_dw7hy6ps --metric rwl
python3 plot_partitions.py \
  cc_results/20261107T012451Z_dw7hy6ps --metric power
```

These save `partition_rwl.png` and `partition_power.png` beside the CSV.

To combine all four metrics in one figure, use `--metric merge`:

```bash
python3 plot_partitions.py \
  cc_results/20261107T012451Z_dw7hy6ps --metric merge
```

The output is `partition_merge.png`. The 2×2 layout contains WNS at upper left,
TNS at upper right, rWL at bottom left, and Power at bottom right. Panels touch
without horizontal or vertical gaps, and legends use larger text and markers. Axis titles
appear once on the outside left and bottom margins, with tick labels only on
the outside axes. The merged figure omits colorbars and keeps each point's
metric color, the top-five labels, and any supplied Balanced Min-Cut star. Color scales
match those in the individual metric plots. PDF and SVG output also support
merge mode through `-o`.

Add `--pareto` to show the Pareto front of the two proxies, **cut size** and
**area imbalance**, minimizing both:

```bash
python3 plot_partitions.py cc_results/20261107T012451Z_dw7hy6ps --metric merge \
  --pareto --max-cost 3000000 100 0.5 0.2 \
  --baseline 1500 250000 2000000 -100 -0.5 0.1
```

Front solutions use triangles connected by a dotted line in increasing cut-size
order. Other measured candidates remain circles. The front is calculated from
all candidate proxy pairs, independently of PPA values, rankings, and color
limits, so it is the same across all four panels. Equal proxy pairs remain on
the front unless another candidate dominates them. A front candidate missing a
panel's metric uses a gray triangle. The supplied baseline is excluded from the
calculation and keeps its star marker. This option also works for individual
metric plots; existing metric colors and rank labels are preserved.

| Metric option | CSV column | Colorbar unit |
| --- | --- | --- |
| `cost` (default) | `cost` | dimensionless |
| `wns` | `wns` | ns |
| `tns` | `tns` | ns |
| `rwl` | `after_routing_wirelength` | µm |
| `power` | `power` | W |

The program reads `[cut size, area imbalance]` from each candidate's `cost` array
in `candidates.json` under `pareto_archive.solutions`. Candidates are numbered
from zero in JSON insertion order, matching the exporter's `source_index` and
the CSV's `idx`; archive keys are not sorted or interpreted as indices. This
proxy cost array is separate from the CSV's scalar PPA `cost`. The five selected metric
values closest to zero are labeled **1–5**, with rank 1 closest, using ascending
absolute values. For PPA cost, routed wirelength, and power, lower values rank first.
For example, `-0.48` ranks ahead of `-1.01`. Ties use the original partition
index; labels are ranks rather than partition IDs. Blue consistently represents
better values and red worse values: WNS/TNS nearer zero appear bluer, and lower
cost/routed wirelength/power appear bluer. Solutions without the selected metric are
omitted from the plot and ranking, except proxy-front candidates shown in gray
with `--pareto`. The default plot requires a populated `cost`
column, produced by summarizing with `--baseline`. Other metrics do not require
cost values. The console lists the labeled ranks, partition indices, and selected metric. Use
`--top-n N` to change the label count.

Cost plots cap the color scale at **4.3** by default. Solutions above that value
remain visible in saturated red and keep their original values and rankings.
The baseline cost is 4. Set `--max-cost N` to adjust the color limit, for example
`--max-cost 5`. The console reports how many points exceed the color limit;
missing measurements are omitted except for gray Pareto-front triangles.
Individual plots accept one limit.
Merge mode accepts exactly four
limits in **rWL, TNS, WNS, Power** order:

```bash
python3 plot_partitions.py cc_results/20261107T012451Z_dw7hy6ps --metric merge \
  --max-cost 3000000 100 0.5 0.2 \
  --baseline 1500 250000 2000000 -100 -0.5 0.1
```

WNS/TNS limits cap absolute magnitudes: a WNS limit of `0.5` or `-0.5` colors
values with `abs(WNS) > 0.5` in saturated red. Limited timing colorbars show
absolute magnitudes. rWL and power use upper color bounds in micrometers and
watts. Each panel keeps all measured solutions and any supplied baseline star;
values beyond the limit use saturated red without stretching the color scale.
Rankings always use the original measurements. Without `--max-cost`, merge mode
and individual non-cost plots use their full measured color range.
The input CSV and its recorded costs are preserved.

Supply the **Balanced Min-Cut** star with `--balanced-min-cut CUT_SIZE
AREA_IMBALANCE VALUE`. These three items are the x coordinate, y coordinate,
and selected metric's value for the star's color. For example, to show a baseline
at `[1500, 250000]` with PPA cost `4`:

```bash
python3 plot_partitions.py cc_results/20261107T012451Z_dw7hy6ps \
  --balanced-min-cut 1500 250000 4
```

The baseline is supplied independently of the candidate archive and CSV.
Omitting the option draws no star. All three values must be finite, and both
coordinates must be nonnegative; WNS/TNS values can be negative. The star and
candidate dots share a color scale that includes the supplied value. Candidate
rankings and labels continue to use only their measured values. If the supplied
baseline value exceeds that metric's `--max-cost` limit, the star stays visible
in saturated red. The console reports the supplied coordinates and metric value without
assigning the baseline a candidate index.

For merge mode, supply all baseline values once with `--baseline CUT_SIZE
AREA_IMBALANCE RWL TNS WNS POWER`. The units are cut count, area imbalance,
micrometers, nanoseconds, nanoseconds, and watts, respectively. For example:

```bash
python3 plot_partitions.py cc_results/20261107T012451Z_dw7hy6ps --metric merge \
  --baseline 1500 250000 2000000 -100 -0.5 0.1
```

All four panels show a **Balanced Min-Cut** star at the supplied cut size and
area imbalance, colored by that panel's baseline metric. All six values must be
finite, and both coordinates must be nonnegative. The baseline is excluded from
candidate rankings. Omitting it draws no star. `--baseline` requires
`--metric merge` and cannot be combined with `--balanced-min-cut`.
The existing merge syntax using four repeated `--balanced-min-cut` inputs in
**WNS, TNS, rWL, Power** order is also supported.

Supply a **Balanced Max-Cut** reference with `--balanced-max-cut`. It uses a
diamond marker and can be shown together with the Balanced Min-Cut star. For an
individual metric, provide `CUT_SIZE AREA_IMBALANCE VALUE`:

```bash
python3 plot_partitions.py cc_results/20261107T012451Z_dw7hy6ps \
  --balanced-min-cut 1500 250000 4 \
  --balanced-max-cut 2500 250000 5
```

For merge mode, provide `CUT_SIZE AREA_IMBALANCE RWL TNS WNS POWER`:

```bash
python3 plot_partitions.py cc_results/20261107T012451Z_dw7hy6ps --metric merge --pareto \
  --baseline 1500 250000 2000000 -100 -0.5 0.1 \
  --balanced-max-cut 2500 250000 2200000 -120 -0.6 0.12
```

Alternatively, repeat `--balanced-max-cut CUT_SIZE AREA_IMBALANCE VALUE` four
times in **WNS, TNS, rWL, Power** order. Both reference types require finite
values and nonnegative coordinates. Their colors share the candidates' metric
scale, including saturation to red above `--max-cost`. Neither reference is
included in candidate rankings or the proxy Pareto-front calculation.

## Runner code

[run.sh](run.sh) loads [config.sh](config.sh) and starts
[lib/submit.py](lib/submit.py). Submission validates settings, reads the prepared
inputs, selects partitions, creates the scratch run, and submits one Slurm array.
Its metadata is written atomically under `logs/`.

[lib/job.sbatch](lib/job.sbatch) stages the runtime and selected inputs, runs the
container, and saves the result archive and final metrics. It also saves partial
artifacts on failure or interruption. [lib/container.sh](lib/container.sh) sources
the project environment, prepares the design from the copied seed, and runs OpenROAD.
