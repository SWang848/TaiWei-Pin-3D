# Set your CC project path here.
export CC_BASE="/home/shang8/projects/aip-mtaylor3/shang8"
# Optional Slurm allocation. Leave empty to use the cluster's default account.
export CC_ACCOUNT="aip-mtaylor3"

# Fixed paths. Edit individually if the folders are in different locations.
export TAIWEI_BASE="$CC_BASE/TaiWei-Pin-3D"
export ORFS_BASE="$CC_BASE/ORFS-Research"
export CC_IMAGE="$CC_BASE/taiwei.sif"
export CC_INPUT_ROOT="$TAIWEI_BASE/partition_experiments_sa"
export CC_OUTPUT_ROOT="$SCRATCH/taiwei"

# Experiment and resource settings, shared by all jobs.
# Memory and time sized from the bp_be pilot; remeasure for other designs.
export CC_PLATFORM="nangate45_3D"
export CC_STD_CELL_TIER="bottom"
export CC_OUTER_ITERATIONS=1
# # bp_be, bp_fe, swerv_wrapper
export CC_CPUS=8
export CC_MEMORY="16G"
export CC_TIME="4:00:00"

# # ariane133
# export CC_CPUS=8
# export CC_MEMORY="32G"
# export CC_TIME="24:00:00"

# # ariane136
# export CC_CPUS=8
# export CC_MEMORY="32G"
# export CC_TIME="6:00:00"

# # bp_multi
# export CC_CPUS=8
# export CC_MEMORY="24G"
# export CC_TIME="4:00:00"

# # black_parrot
# export CC_CPUS=8
# export CC_MEMORY="32G"
# export CC_TIME="8:00:00"

# # bp_quad
# export CC_CPUS=8
# export CC_MEMORY="40G"
# export CC_TIME="24:00:00"
