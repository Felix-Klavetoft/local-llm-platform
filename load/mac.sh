least_battery_percent=25

power_source() {
	pmset -g batt | sed -n "s/.*drawing from '\(.*\)'/\1/p"
}

battery_percent() {
	pmset -g batt | sed -n 's/.*[^0-9]\([0-9]*\)%.*/\1/p'
}

swapped_out() {
	vm_stat | awk '/^Swapouts/ { gsub(/\./, ""); print $2 }'
}

check_mac() {
	local why=
	if [ "$(power_source)" != "$first_power_source" ]; then
		why="the power source changed to $(power_source)"
	elif [ "$(power_source)" != "AC Power" ] && [ "$(battery_percent)" -lt "$least_battery_percent" ]; then
		why="the battery is at $(battery_percent)%"
	elif [ "$(sysctl -n kern.memorystatus_vm_pressure_level)" != 1 ]; then
		why="macOS warns about memory"
	elif [ "$(swapped_out)" != "$first_swapped_out" ]; then
		why="macOS wrote $(($(swapped_out) - first_swapped_out)) pages to swap"
	fi
	[ -z "$why" ] || fail "the round stopped: $why"
}

describe_mac() {
	echo "$(power_source), battery $(battery_percent)%, power mode $(pmset -g | awk '$1 == "powermode" { print $2 }'), $(memory_pressure -Q | sed -n 's/.*percentage: //p') of the memory free, load $(sysctl -n vm.loadavg | tr -d '{}' | xargs)"
}

hardware() {
	echo "$(sysctl -n machdep.cpu.brand_string), $(($(sysctl -n hw.memsize) / 1073741824)) GB, macOS $(sw_vers -productVersion)"
}

first_power_source=$(power_source)
first_swapped_out=$(swapped_out)
