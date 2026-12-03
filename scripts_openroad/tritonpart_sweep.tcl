# Run the explicit parameter grid against one loaded TaiWei 2D seed.
source $::env(OPENROAD_SCRIPTS_DIR)/load.tcl
source $::env(OPENROAD_SCRIPTS_DIR)/tier_partition_helpers.tcl

proc write_partition_vertices {path} {
  set block [ord::get_db_block]
  set output [open $path w]
  try {
    # TritonPart gives each participating port and instance a nonnegative vertex ID.
    foreach vertex [concat [$block getBTerms] [$block getInsts]] {
      set property [odb::dbIntProperty_find $vertex vertex_id]
      if {$property ne "NULL" && [odb::dbIntProperty_getValue $property] >= 0} {
        puts $output [$vertex getName]
      }
    }
  } finally {
    close $output
  }
}

set seed_dir $::env(RESULTS_DIR)
load_design [file join $seed_dir 2_2_floorplan_io.odb] [file join $seed_dir 1_synth.sdc] "TritonPart logic-on-logic sweep"

set sweep_dir $::env(TRITONPART_SWEEP_DIR)
set plan_file [file join $sweep_dir plan.tsv]
set plan [open $plan_file r]
set manifest [open [file join $sweep_dir manifest.tsv] w]
set vertices_file [file join $sweep_dir vertices.txt]
try {
  set header [gets $plan]
  set metrics_fields {instances_0 instances_1 area_0_um2 area_1_um2 area_imbalance_um2
    area_ratio_0 area_ratio_1 balance_error cut_nets cut_pin_partition runtime_seconds partition_file metadata_file}
  puts $manifest "$header\t[join $metrics_fields "\t"]"
  set dbu [_get_dbu]
  set area_scale [expr {double($dbu) * $dbu}]
  while {[gets $plan row] >= 0} {
    lassign [split $row "\t"] config_id _ _ _ ub share0 share1 seed timing_aware \
      net_factor path_factor snaking_factor
    set base_balance [list $share0 $share1]
    set timing_weights {}
    if {$timing_aware} {
      set timing_weights [list -net_timing_factor $net_factor -path_timing_factor $path_factor \
        -path_snaking_factor $snaking_factor]
    }
    set relative_partition [file join runs $config_id partition.txt]
    set solution [file join $sweep_dir $relative_partition]
    file mkdir [file dirname $solution]
    set start [clock microseconds]
    run_triton_part $solution $ub $seed $base_balance $timing_aware $timing_weights
    set runtime [expr {([clock microseconds] - $start) / 1e6}]
    if {![file exists $vertices_file]} {
      write_partition_vertices $vertices_file
    }

    set stats [calc_part_area_balance_from_solution $solution $base_balance]
    set area0 [expr {[dict get $stats area0] / $area_scale}]
    set area1 [expr {[dict get $stats area1] / $area_scale}]
    set imbalance [expr {abs($area0 - $area1)}]
    set ratio0 [dict get $stats ratio0]
    set ratio1 [dict get $stats ratio1]
    set pin $::PIN_PARTITION_MODE_B
    set cut [calc_cut_nets_from_solution $solution $::IGNORE_NET_NAMES "" $pin]

    set metrics [list [dict get $stats count0] [dict get $stats count1] $area0 $area1 $imbalance \
      $ratio0 $ratio1 [dict get $stats balance_err] $cut $pin $runtime $relative_partition [file join runs $config_id solution.json]]
    puts $manifest "$row\t[join $metrics "\t"]"
    flush $manifest
    puts "INFO [_ts]: $config_id cut_nets=$cut area_ratio={$ratio0 $ratio1} runtime_seconds=$runtime"
    flush stdout
  }
} finally {
  close $plan
  close $manifest
}
