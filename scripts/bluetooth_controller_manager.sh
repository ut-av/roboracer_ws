#!/bin/bash
# Bluetooth Controller Management Script
# Helper script for managing joystick controller bindings

SAVED_MAC_FILE="$HOME/roboracer_ws/car/joystick_controller_mac.txt"

show_help() {
    cat << EOF
Bluetooth Controller Management Script

Usage: $0 [command]

Commands:
    pair [MAC]  Interactive 1-command PS4 controller pairing (USB handshake -> BT pair/trust/connect)
    show        Show the currently saved controller MAC address
    clear       Remove the saved controller binding
    list        List all paired Bluetooth devices
    connected   Show currently connected Bluetooth devices
    unpair      Remove all paired controllers
    reset       Full reset (clear saved MAC and unpair all controllers)
    help        Show this help message

Examples:
    $0 pair         # Pair a PS4 controller step-by-step
    $0 show         # See which controller is saved
    $0 clear        # Forget current controller
    $0 reset        # Start fresh with new pairing

After clearing or resetting, restart the joystick driver to pair a new controller.
EOF
}

show_saved() {
    if [ -f "$SAVED_MAC_FILE" ]; then
        MAC=$(cat "$SAVED_MAC_FILE")
        echo "Saved controller MAC: $MAC"
        
        # Try to get the device name
        NAME=$(bluetoothctl info "$MAC" 2>/dev/null | grep "Name:" | cut -d' ' -f2-)
        if [ -n "$NAME" ]; then
            echo "Device name: $NAME"
        fi
        
        # Check if it's currently connected
        if bluetoothctl info "$MAC" 2>/dev/null | grep -q "Connected: yes"; then
            echo "Status: CONNECTED ✓"
        else
            echo "Status: Not connected"
        fi
    else
        echo "No saved controller found."
        echo "Run the joystick driver to pair a controller."
    fi
}

clear_saved() {
    if [ -f "$SAVED_MAC_FILE" ]; then
        MAC=$(cat "$SAVED_MAC_FILE")
        rm "$SAVED_MAC_FILE"
        echo "Cleared saved controller: $MAC"
        echo "Restart the joystick driver to pair a new controller."
    else
        echo "No saved controller to clear."
    fi
}

list_paired() {
    echo "Paired Bluetooth devices:"
    bluetoothctl devices Paired 2>/dev/null | while read -r line; do
        MAC=$(echo "$line" | awk '{print $2}')
        NAME=$(echo "$line" | cut -d' ' -f3-)
        
        if bluetoothctl info "$MAC" 2>/dev/null | grep -q "Connected: yes"; then
            echo "  [CONNECTED] $MAC - $NAME"
        else
            echo "  [paired]    $MAC - $NAME"
        fi
    done
}

show_connected() {
    echo "Connected Bluetooth devices:"
    bluetoothctl devices Connected 2>/dev/null | while read -r line; do
        MAC=$(echo "$line" | awk '{print $2}')
        NAME=$(echo "$line" | cut -d' ' -f3-)
        echo "  $MAC - $NAME"
    done
}

unpair_all() {
    echo "Removing all paired controllers..."
    bluetoothctl devices Paired 2>/dev/null | grep -i -E '(controller|gamepad|joystick|xbox|playstation|dualshock|dualsense|joy-con|nintendo|wireless controller)' | while read -r line; do
        MAC=$(echo "$line" | awk '{print $2}')
        NAME=$(echo "$line" | cut -d' ' -f3-)
        echo "  Removing: $MAC - $NAME"
        bluetoothctl remove "$MAC" 2>/dev/null
    done
    echo "Done."
}

reset_all() {
    echo "=== Full Reset ==="
    clear_saved
    unpair_all
    echo ""
    echo "Reset complete. Restart the joystick driver to pair a new controller."
}

find_usb_ps4_mac() {
    local connected
    connected="$(bluetoothctl devices Connected 2>/dev/null || true)"
    local p raw mac
    for p in /sys/class/power_supply/ps-controller-battery-*; do
        [ -e "$p" ] || continue
        raw="${p##*ps-controller-battery-}"
        mac="$(printf '%s' "$raw" | tr '-' ':' | tr '[:lower:]' '[:upper:]')"
        [[ "$mac" =~ ^([0-9A-F]{2}:){5}[0-9A-F]{2}$ ]] || continue
        if printf '%s\n' "$connected" | grep -qi "$mac"; then
            continue
        fi
        printf '%s\n' "$mac"
        return 0
    done
    return 1
}

find_usb_ps4_sysfs() {
    local target_mac="$1"
    local p raw mac
    for p in /sys/class/power_supply/ps-controller-battery-*; do
        [ -e "$p" ] || continue
        raw="${p##*ps-controller-battery-}"
        mac="$(printf '%s' "$raw" | tr '-' ':' | tr '[:lower:]' '[:upper:]')"
        if [ "$mac" = "$target_mac" ]; then
            printf '%s\n' "$p"
            return 0
        fi
    done
    return 1
}

find_joystick_dev() {
    local dev name base
    for dev in /sys/class/input/js*; do
        [ -e "$dev" ] || continue
        base="${dev##*/}"
        name="$(cat "$dev/device/name" 2>/dev/null || true)"
        if printf '%s' "$name" | grep -qiE 'ILITEK|Mouse|Touch|Keyboard|Trackpad'; then
            continue
        fi
        printf '/dev/input/%s (%s)\n' "$base" "${name:-unknown}"
        return 0
    done
    return 1
}

pair_controller() {
    local mac="${1:-}"
    local skip_usb=0
    local ps_path=""

    if ! command -v bluetoothctl >/dev/null 2>&1 || ! bluetoothctl show >/dev/null 2>&1; then
        echo "ERROR: Cannot reach the host Bluetooth daemon (bluetoothctl)." >&2
        echo "Run this command in a plain SSH shell on the car (not inside a container)." >&2
        return 1
    fi

    if ! grep -qw '^hid_playstation' /proc/modules; then
        echo "ERROR: hid-playstation kernel driver is not loaded." >&2
        echo "Install it first:  ~/roboracer_ws/scripts/install_ds4_driver.sh" >&2
        return 1
    fi

    bluetoothctl power on >/dev/null 2>&1 || true

    if [ -n "$mac" ]; then
        mac="$(printf '%s' "$mac" | tr '-' ':' | tr '[:lower:]' '[:upper:]')"
        if [[ ! "$mac" =~ ^([0-9A-F]{2}:){5}[0-9A-F]{2}$ ]]; then
            echo "ERROR: Invalid MAC address '$1' (expected AA:BB:CC:DD:EE:FF)." >&2
            return 1
        fi
        echo "Using provided controller MAC: $mac"
    else
        mac="$(find_usb_ps4_mac || true)"
        if [ -z "$mac" ]; then
            echo "Step 1/3: Plug the PS4 controller into the car via USB..."
            echo "          (Required for PS4 clones; press Enter to skip USB for a genuine Sony PS4.)"
            while [ -z "$mac" ]; do
                if [ -t 0 ]; then
                    if IFS= read -r -t 0.5 _line; then
                        skip_usb=1
                        break
                    fi
                else
                    sleep 0.5
                fi
                mac="$(find_usb_ps4_mac || true)"
            done
        fi

        if [ -n "$mac" ]; then
            echo "Detected PS4 controller over USB: $mac"
            sleep 1
            ps_path="$(find_usb_ps4_sysfs "$mac" || true)"
            if [ -n "$ps_path" ] && [ -e "$ps_path" ]; then
                echo "Step 2/3: Unplug the USB cable now..."
                while [ -e "$ps_path" ]; do
                    sleep 0.5
                done
                sleep 0.5
            fi
        fi
    fi

    if [ -n "$mac" ] && bluetoothctl info "$mac" 2>/dev/null | grep -q "Connected: yes"; then
        echo "Controller $mac is already paired and connected."
    else
        if [ -n "$mac" ]; then
            bluetoothctl remove "$mac" >/dev/null 2>&1 || true
        fi

        local scan_pid="" scan_log=""
        cleanup_scan() {
            if [ -n "${scan_pid:-}" ] && kill -0 "$scan_pid" 2>/dev/null; then
                kill "$scan_pid" 2>/dev/null || true
                wait "$scan_pid" 2>/dev/null || true
            fi
            bluetoothctl scan off >/dev/null 2>&1 || true
            if [ -n "${scan_log:-}" ]; then
                rm -f "$scan_log"
            fi
            scan_pid=""
            scan_log=""
        }
        on_interrupt() {
            trap - EXIT INT TERM
            cleanup_scan
            echo ""
            echo "Pairing cancelled."
            exit 130
        }
        trap cleanup_scan EXIT
        trap on_interrupt INT TERM

        scan_log="$(mktemp)"
        echo "Step 3/3: Hold SHARE + PS (~5 s) until the light bar double-blinks..."
        bluetoothctl --timeout 90 scan on >"$scan_log" 2>&1 &
        scan_pid=$!

        local found=0 elapsed=0 line cand
        while [ "$elapsed" -lt 120 ]; do
            if [ -n "$mac" ]; then
                if bluetoothctl devices 2>/dev/null | grep -qi "$mac"; then
                    found=1
                    break
                fi
            elif [ -n "$scan_log" ] && [ -r "$scan_log" ]; then
                while IFS= read -r cand; do
                    if ! bluetoothctl info "$cand" 2>/dev/null | grep -q "Connected: yes"; then
                        mac="$cand"
                        found=1
                        break 2
                    fi
                done < <(
                    tr -d '\r' <"$scan_log" 2>/dev/null \
                        | sed -E $'s/\x1b\\[[0-9;]*[a-zA-Z]//g' \
                        | sed -nE 's/.*Device ([0-9A-Fa-f:]{17}) .*Wireless Controller.*/\1/p' \
                        | tr '[:lower:]' '[:upper:]'
                )
            fi
            sleep 0.5
            elapsed=$((elapsed + 1))
        done

        if [ "$found" -ne 1 ] || [ -z "$mac" ]; then
            cleanup_scan
            trap - EXIT INT TERM
            echo "" >&2
            echo "ERROR: Timed out waiting for PS4 controller in pairing mode." >&2
            echo "Troubleshooting:" >&2
            echo "  - If using a PS4 clone, make sure you plugged it in via USB first (Step 1)." >&2
            echo "  - Hold SHARE + PS (~5 s) until the light bar flashes in rapid double blinks." >&2
            return 1
        fi

        echo "Found $mac — pairing, trusting, and connecting..."
        if ! bluetoothctl info "$mac" 2>/dev/null | grep -q "Paired: yes"; then
            bluetoothctl --agent NoInputNoOutput --timeout 20 pair "$mac" >/dev/null 2>&1 || true
            if ! bluetoothctl info "$mac" 2>/dev/null | grep -q "Paired: yes"; then
                sleep 1
                bluetoothctl --agent NoInputNoOutput --timeout 20 pair "$mac"
            fi
        fi

        bluetoothctl trust "$mac" >/dev/null

        if ! bluetoothctl info "$mac" 2>/dev/null | grep -q "Connected: yes"; then
            bluetoothctl --timeout 15 connect "$mac" >/dev/null 2>&1 || true
            if ! bluetoothctl info "$mac" 2>/dev/null | grep -q "Connected: yes"; then
                sleep 1
                bluetoothctl --timeout 15 connect "$mac"
            fi
        fi

        cleanup_scan
        trap - EXIT INT TERM
    fi

    if ! bluetoothctl info "$mac" 2>/dev/null | grep -q "Connected: yes"; then
        echo "ERROR: Paired $mac, but failed to connect. Press PS once or re-run '$0 pair'." >&2
        return 1
    fi

    local joy_info="" tries=0 cap=""
    while [ "$tries" -lt 10 ]; do
        joy_info="$(find_joystick_dev || true)"
        [ -n "$joy_info" ] && break
        sleep 0.5
        tries=$((tries + 1))
    done

    ps_path="$(find_usb_ps4_sysfs "$mac" || true)"
    if [ -n "$ps_path" ] && [ -r "$ps_path/capacity" ]; then
        cap="$(cat "$ps_path/capacity" 2>/dev/null || true)"
    fi

    echo ""
    echo "Success! Controller $mac is paired, trusted, and connected."
    if [ -n "$joy_info" ]; then
        echo "  Joystick device: $joy_info"
    else
        echo "  Joystick devices: $(ls /dev/input/js* 2>/dev/null | tr '\n' ' ')"
    fi
    [ -n "$cap" ] && echo "  Battery: ${cap}%"
    echo ""
    echo "If an Airfield plan (e.g. teleop or car_calibration) is already running,"
    echo "restart the joystick pane (Ctrl-C, Up Arrow, Enter) or run:"
    echo "  airfield project down && airfield project up <plan>"
}

# Main command handling
case "${1:-help}" in
    pair)
        pair_controller "${2:-}"
        ;;
    show)
        show_saved
        ;;
    clear)
        clear_saved
        ;;
    list)
        list_paired
        ;;
    connected)
        show_connected
        ;;
    unpair)
        unpair_all
        ;;
    reset)
        reset_all
        ;;
    help|--help|-h)
        show_help
        ;;
    *)
        echo "Unknown command: $1"
        echo ""
        show_help
        exit 1
        ;;
esac
