# Export pin and timing data for the DOPP features of the shared seed.
source $::env(OPENROAD_SCRIPTS_DIR)/read_liberty.tcl
foreach lef $::env(LEF_FILES) {
  read_lef $lef
}
read_def [file join $::env(RESULTS_DIR) 2_2_floorplan_io.def]

set input [open $::env(DOPP_VERTICES_FILE) r]
try {
  set vertices [dict create]
  while {[gets $input name] >= 0} {
    dict set vertices $name 1
  }
} finally {
  close $input
}

set block [ord::get_db_block]
set names [dict create]
set matched [dict create]
foreach vertex [concat [$block getBTerms] [$block getInsts]] {
  set name [$vertex getName]
  if {![dict exists $vertices $name]} {
    # Some OpenDB versions add another escape when reading these DEF names.
    set name [string map [list {\\[} {\[} {\\]} {\]} {\\/} {\/}] $name]
  }
  if {[dict exists $vertices $name]} {
    if {[dict exists $matched $name]} { error "Ambiguous partition vertex: $name" }
    dict set names $vertex $name
    dict set matched $name 1
  }
}
if {[dict size $matched] != [dict size $vertices]} {
  error "Matched [dict size $matched] of [dict size $vertices] partition vertices in the shared seed DEF"
}

proc write_dopp_cell_pins {path block names} {
  set output [open $path w]
  try {
    puts $output "vertex\tsignal_pins\tarea_dbu2"
    foreach port [$block getBTerms] {
      if {[dict exists $names $port]} {
        puts $output "[dict get $names $port]\t0\t0"
      }
    }
    set master_data [dict create]
    foreach inst [$block getInsts] {
      if {![dict exists $names $inst]} { continue }
      set master [$inst getMaster]
      if {![dict exists $master_data $master]} {
        set count 0
        foreach pin [$master getMTerms] {
          if {[$pin getSigType] ni {POWER GROUND}} { incr count }
        }
        set area [expr {[$master getWidth] * [$master getHeight]}]
        dict set master_data $master "$count\t$area"
      }
      puts $output "[dict get $names $inst]\t[dict get $master_data $master]"
    }
  } finally {
    close $output
  }
}

if {[info exists ::env(DOPP_CELL_PINS_FILE)]} {
  write_dopp_cell_pins $::env(DOPP_CELL_PINS_FILE) $block $names
}

if {[llength [info commands sta::cmd_scene]]} {
  set context [sta::cmd_scene]
} else {
  set context [sta::cmd_corner]
}

set pin_caps [dict create]
set output [open $::env(DOPP_SINK_CAPACITANCE_FILE) w]
try {
  puts $output "driver\tsink\tcapacitance_f"
  foreach net [$block getNets] {
    if {[$net getSigType] in {POWER GROUND}} { continue }
    set drivers [dict create]
    set sinks [list]
    foreach port [$net getBTerms] {
      if {[$port getIoType] eq "INPUT" && [dict exists $names $port]} {
        dict set drivers [dict get $names $port] 1
      }
    }
    foreach pin [$net getITerms] {
      set inst [$pin getInst]
      if {![dict exists $names $inst]} { continue }
      switch -- [$pin getIoType] {
        OUTPUT { dict set drivers [dict get $names $inst] 1 }
        INPUT { lappend sinks $pin }
      }
    }
    if {![llength $sinks] || ![dict size $drivers]} { continue }
    if {[dict size $drivers] > 1} {
      error "Multiple partition drivers on net [$net getName]"
    }
    set driver [lindex [dict keys $drivers] 0]
    foreach pin $sinks {
      set mterm [$pin getMTerm]
      if {![dict exists $pin_caps $mterm]} {
        set master [[[$pin getInst] getMaster] getName]
        set cell [sta::find_liberty_cell $master]
        set pin_name [$mterm getName]
        if {$cell eq "NULL"} { error "Missing Liberty cell for $master/$pin_name" }
        set liberty_pin [$cell find_liberty_port $pin_name]
        if {$liberty_pin eq "NULL"} { error "Missing Liberty pin for $master/$pin_name" }
        dict set pin_caps $mterm [$liberty_pin capacitance $context max]
      }
      set sink [dict get $names [$pin getInst]]
      puts $output "$driver\t$sink\t[dict get $pin_caps $mterm]"
    }
  }
} finally {
  close $output
}

if {[info exists ::env(DOPP_TIMING_FILE)]} {
  source $::env(OPENROAD_SCRIPTS_DIR)/export_dopp_timing.tcl
  write_dopp_timing $::env(DOPP_TIMING_FILE) $block $names
  if {[info exists ::env(DOPP_TIMING_PATHS_FILE)]} {
    write_dopp_timing_paths $::env(DOPP_TIMING_PATHS_FILE) $names
  }
}
