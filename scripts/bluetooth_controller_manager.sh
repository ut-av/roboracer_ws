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
    local found_bt=0 line MAC NAME info_out note joy_info
    while read -r line; do
        [ -n "$line" ] || continue
        found_bt=1
        MAC=$(echo "$line" | awk '{print $2}')
        NAME=$(echo "$line" | cut -d' ' -f3-)
        info_out="$(bluetoothctl info "$MAC" 2>/dev/null || true)"
        note=""
        if printf '%s\n' "$info_out" | grep -q "Bonded: no"; then
            note=" [NOT BONDED - re-run 'airfield run pair-joystick']"
        fi
        echo "  $MAC - $NAME$note"
    done < <(bluetoothctl devices Connected 2>/dev/null || true)
    if [ "$found_bt" -eq 0 ]; then
        echo "  (none)"
    fi
    joy_info="$(find_joystick_dev || true)"
    if [ -n "$joy_info" ]; then
        echo "Joystick device: $joy_info"
    else
        echo "Joystick device: (none)"
    fi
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
    local p dev_path raw mac
    for p in /sys/class/power_supply/ps-controller-battery-*; do
        [ -e "$p" ] || continue
        dev_path="$(readlink -f "$p/device" 2>/dev/null || true)"
        case "$dev_path" in
            */0003:*|*/usb*) ;;
            *) continue ;;
        esac
        raw="${p##*ps-controller-battery-}"
        mac="$(printf '%s' "$raw" | tr '-' ':' | tr '[:lower:]' '[:upper:]')"
        [[ "$mac" =~ ^([0-9A-F]{2}:){5}[0-9A-F]{2}$ ]] || continue
        printf '%s\n' "$mac"
        return 0
    done
    return 1
}

find_usb_ps4_sysfs() {
    local target_mac="$1"
    local p dev_path raw mac
    for p in /sys/class/power_supply/ps-controller-battery-*; do
        [ -e "$p" ] || continue
        dev_path="$(readlink -f "$p/device" 2>/dev/null || true)"
        case "$dev_path" in
            */0003:*|*/usb*) ;;
            *) continue ;;
        esac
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

    local scan_pid=""
    cleanup_scan() {
        if [ -n "${scan_pid:-}" ] && kill -0 "$scan_pid" 2>/dev/null; then
            kill "$scan_pid" 2>/dev/null || true
            wait "$scan_pid" 2>/dev/null || true
        fi
        bluetoothctl scan off >/dev/null 2>&1 || true
        bluetoothctl pairable off >/dev/null 2>&1 || true
        scan_pid=""
    }
    on_interrupt() {
        trap - EXIT INT TERM
        cleanup_scan
        echo ""
        echo "Pairing cancelled."
        exit 130
    }
    trap on_interrupt INT TERM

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
            while [ -z "$mac" ]; do
                sleep 0.5
                mac="$(find_usb_ps4_mac || true)"
            done
        fi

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

    local existing_info="" joy_info=""
    existing_info="$(bluetoothctl info "$mac" 2>/dev/null || true)"
    joy_info="$(find_joystick_dev || true)"

    if printf '%s\n' "$existing_info" | grep -q "Bonded: yes" \
        && printf '%s\n' "$existing_info" | grep -q "Connected: yes" \
        && [ -n "$joy_info" ]; then
        echo "Controller $mac is already bonded and connected ($joy_info)."
    else
        bluetoothctl disconnect "$mac" >/dev/null 2>&1 || true
        bluetoothctl remove "$mac" >/dev/null 2>&1 || true

        trap cleanup_scan EXIT
        bluetoothctl pairable on >/dev/null

        echo "Step 3/3: Hold SHARE + PS (~5 s) until the light bar double-blinks..."
        bluetoothctl --timeout 90 scan on >/dev/null 2>&1 &
        scan_pid=$!

        local found=0 elapsed=0
        while [ "$elapsed" -lt 120 ]; do
            if bluetoothctl devices 2>/dev/null | grep -qi "$mac"; then
                found=1
                break
            fi
            sleep 0.5
            elapsed=$((elapsed + 1))
        done

        if [ "$found" -ne 1 ]; then
            cleanup_scan
            trap - EXIT INT TERM
            echo "" >&2
            echo "ERROR: Timed out waiting for PS4 controller $mac in pairing mode." >&2
            echo "Troubleshooting:" >&2
            echo "  - Hold SHARE + PS (~5 s) until the light bar flashes in rapid double blinks." >&2
            echo "  - If it fails to enter pairing mode, re-run and plug in via USB when prompted." >&2
            return 1
        fi

        # Trust before pairing so incoming PSM 17 HID connections from the
        # controller are authorized immediately instead of failing with
        # "Authentication attempt without agent".
        bluetoothctl trust "$mac" >/dev/null 2>&1 || true

        echo "Found $mac — make sure the controller is still in pairing mode (light bar double-flashing)."
        echo "If it is no longer double-flashing, hold SHARE + PS (~5 s) to put it in pairing mode again."
        is_bonded_and_paired() {
            local info
            info="$(bluetoothctl info "$mac" 2>/dev/null || true)"
            printf '%s\n' "$info" | grep -q "Paired: yes" && printf '%s\n' "$info" | grep -q "Bonded: yes"
        }

        run_bt_pair() {
            bluetoothctl --agent NoInputNoOutput --timeout 20 pair "$mac" 2>&1 \
                | sed -u 's/Pairing successful/Pairing successful — finishing setup (trusting, connecting, and verifying joystick), please wait.../' \
                || true
        }

        if ! is_bonded_and_paired; then
            run_bt_pair
            if ! is_bonded_and_paired; then
                echo "Bonding did not complete. Make sure the controller is still double-flashing (hold SHARE + PS ~5 s if not), retrying..."
                sleep 2
                run_bt_pair
            fi
        fi

        if ! is_bonded_and_paired; then
            cleanup_scan
            trap - EXIT INT TERM
            echo "ERROR: Failed to bond with $mac (LinkKey not saved; Bonded: no)." >&2
            echo "Re-run 'airfield run pair-joystick' and hold SHARE + PS until rapid double-blinks." >&2
            return 1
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

    trap - INT TERM

    local final_info=""
    final_info="$(bluetoothctl info "$mac" 2>/dev/null || true)"
    if ! printf '%s\n' "$final_info" | grep -q "Bonded: yes" \
        || ! printf '%s\n' "$final_info" | grep -q "Connected: yes"; then
        echo "ERROR: $mac is not both bonded and connected. Re-run 'airfield run pair-joystick'." >&2
        return 1
    fi

    echo "Connected — waiting for joystick input device (/dev/input/js*)..."
    local tries=0 cap=""
    joy_info=""
    while [ "$tries" -lt 16 ]; do
        joy_info="$(find_joystick_dev || true)"
        [ -n "$joy_info" ] && break
        sleep 0.5
        tries=$((tries + 1))
    done

    if [ -z "$joy_info" ]; then
        echo "ERROR: Bluetooth connected to $mac, but no /dev/input/js* joystick device was created." >&2
        echo "Check 'journalctl -u bluetooth -n 30' and re-run 'airfield run pair-joystick'." >&2
        return 1
    fi

    local p raw cand cap_file=""
    for p in /sys/class/power_supply/ps-controller-battery-*; do
        [ -e "$p" ] || continue
        raw="${p##*ps-controller-battery-}"
        cand="$(printf '%s' "$raw" | tr '-' ':' | tr '[:lower:]' '[:upper:]')"
        if [ "$cand" = "$mac" ] && [ -r "$p/capacity" ]; then
            cap_file="$p/capacity"
            break
        fi
    done
    [ -n "$cap_file" ] && cap="$(cat "$cap_file" 2>/dev/null || true)"

    echo ""
    echo "Success! Controller $mac is bonded, trusted, and connected."
    echo "  Joystick device: $joy_info"
    [ -n "$cap" ] && echo "  Battery: ${cap}%"
    echo ""
    echo "If an Airfield plan (e.g. teleop or car_calibration) is already running,"
    echo "restart it so the new controller is picked up:"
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
