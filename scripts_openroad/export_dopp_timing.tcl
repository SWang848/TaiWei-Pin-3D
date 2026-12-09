# Export setup timing for the shared, unpartitioned seed.

proc dopp_timed_loads_by_net {names} {
  set loads [dict create]
  foreach pin [get_pins -hierarchical -quiet *] {
    if {![$pin is_load]} { continue }
    set iterm [sta::sta_to_db_pin $pin]
    if {$iterm eq "NULL" || ![dict exists $names [$iterm getInst]]} { continue }
    set net [$iterm getNet]
    if {$net ne "NULL"} {
      dict lappend loads $net $pin
    }
  }
  foreach port [get_ports -quiet *] {
    set pin [sta::get_port_pin_error port $port]
    if {![$pin is_load]} { continue }
    set bterm [sta::sta_to_db_port $port]
    if {$bterm eq "NULL" || ![dict exists $names $bterm]} { continue }
    set net [$bterm getNet]
    if {$net ne "NULL"} {
      dict lappend loads $net $pin
    }
  }
  return $loads
}

proc dopp_min_sink_slack {sinks} {
  set min_slack Inf
  set has_vertex_slack [llength [info commands ::sta::Vertex_slack]]
  foreach pin $sinks {
    foreach vertex [$pin vertices] {
      if {$vertex eq "NULL"} { continue }
      if {$has_vertex_slack} {
        set slack [$vertex slack max]
      } else {
        set path [sta::vertex_worst_slack_path $vertex max]
        if {$path eq "NULL"} { continue }
        set slack [$path slack]
      }
      # OpenSTA uses +/-1e30 seconds for missing timing values.
      if {abs($slack) < 1e30 && $slack < $min_slack} {
        set min_slack $slack
      }
    }
  }
  return $min_slack
}

proc dopp_worst_normalized_setup_slack {sinks clocks_by_period} {
  # A through-list matches paths through any of the sink pins. For a fixed
  # capture period, the minimum over those paths is the minimum over the pins.
  set worst {}
  set worst_normalized Inf
  dict for {period clocks} $clocks_by_period {
    foreach path [find_timing_paths -path_delay max -through $sinks -to $clocks -sort_by_slack] {
      if {[$path is_unconstrained] || [$path target_clk] ni $clocks} { continue }
      set slack [$path slack]
      set normalized [expr {$slack / $period}]
      if {$normalized < $worst_normalized} {
        set worst_normalized $normalized
        set worst [list $slack $period]
      }
    }
  }
  return $worst
}

proc write_dopp_timing {path block names} {
  read_sdc [file join $::env(RESULTS_DIR) 1_synth.sdc]
  set derate [file join $::env(PLATFORM_DIR) derate.tcl]
  if {[file exists $derate]} { source $derate }
  source $::env(SET_RC_TCL)

  set clocks_by_period [dict create]
  foreach clock [all_clocks] {
    set period [$clock period]
    if {$period > 0} {
      dict lappend clocks_by_period $period $clock
    }
  }

  set output [open $path w]
  try {
    puts $output "net\tsetup_slack_s\tclock_period_s\tvertices"
    if {![dict size $clocks_by_period]} { return }
    sta::find_requireds
    set loads [dopp_timed_loads_by_net $names]
    # Read the original pin slacks before any clock-filtered path query.
    set min_slacks [dict create]
    dict for {net sinks} $loads {
      if {[$net getSigType] in {POWER GROUND}} { continue }
      set slack [dopp_min_sink_slack $sinks]
      if {$slack ne "Inf"} { dict set min_slacks $net $slack }
    }
    set periods [dict keys $clocks_by_period]
    dict for {net slack} $min_slacks {
      set endpoints [dict create]
      foreach pin [$net getITerms] {
        set inst [$pin getInst]
        if {[dict exists $names $inst]} { dict set endpoints [dict get $names $inst] 1 }
      }
      foreach port [$net getBTerms] {
        if {[dict exists $names $port]} { dict set endpoints [dict get $names $port] 1 }
      }
      if {[dict size $endpoints] < 2} { continue }
      if {[llength $periods] == 1} {
        set timing [list $slack [lindex $periods 0]]
      } else {
        set timing [dopp_worst_normalized_setup_slack [dict get $loads $net] $clocks_by_period]
      }
      if {[llength $timing]} {
        puts $output [join [list [$net getName] {*}$timing {*}[dict keys $endpoints]] "\t"]
      }
    }
  } finally {
    close $output
  }
}

proc dopp_path_cell_connections {path names} {
  set connections {}
  set driver ""
  set driver_net "NULL"
  set release_point [llength [info commands ::sta::delete_path_ref]]
  foreach point [get_property $path points] {
    set pin [$point pin]
    if {$release_point} { sta::delete_path_ref $point }
    set cell ""
    set net "NULL"
    set iterm [sta::sta_to_db_pin $pin]
    if {$iterm ne "NULL"} {
      set inst [$iterm getInst]
      if {[dict exists $names $inst]} {
        set cell [dict get $names $inst]
        set net [$iterm getNet]
        if {$driver ne "" && $driver ne $cell && $net ne "NULL"
            && $net eq $driver_net && [$pin is_load]} {
          lappend connections $driver $cell
        }
      }
    }
    # A port or unmapped cell breaks adjacency just like any non-driver point.
    if {$cell ne "" && [$pin is_driver]} {
      set driver $cell
      set driver_net $net
    } else {
      set driver ""
      set driver_net "NULL"
    }
  }
  return $connections
}

proc write_dopp_timing_paths {path names} {
  set output [open $path w]
  try {
    puts $output "endpoint\tcapture_clock\tsetup_slack_s\tclock_period_s\tcell_connections"
    set endpoint_count [sta::endpoint_count]
    if {$endpoint_count == 0} { return }
    foreach clock [all_clocks] {
      set period [$clock period]
      if {$period <= 0} { continue }
      # A group cannot have more rows than endpoints when one path per endpoint
      # is requested. Merge endpoints reported in more than one path group.
      set worst_paths [dict create]
      foreach timing_path [find_timing_paths -path_delay max -to $clock -group_count $endpoint_count] {
        if {[$timing_path is_unconstrained] || [$timing_path target_clk] ne $clock} { continue }
        set slack [$timing_path slack]
        if {abs($slack) >= 1e30} { continue }
        set endpoint [get_property $timing_path endpoint]
        if {![dict exists $worst_paths $endpoint] || $slack < [lindex [dict get $worst_paths $endpoint] 0]} {
          dict set worst_paths $endpoint [list $slack $timing_path]
        }
      }
      set clock_name [get_full_name $clock]
      dict for {endpoint record} $worst_paths {
        lassign $record slack timing_path
        set connections [dopp_path_cell_connections $timing_path $names]
        puts $output [join [list [get_full_name $endpoint] $clock_name $slack $period {*}$connections] "\t"]
      }
    }
  } finally {
    close $output
  }
}
