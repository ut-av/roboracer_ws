#!/bin/bash
#
# Checkout or update all roboracer_ws subpackages into packages/.
# Uses `airfield subpackages` when available (canonical Airfield workflow), with
# a portable git fallback matching airfield.yaml's subprojects list.
#
set -euo pipefail

THIS_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
PROJECT_ROOT="$(realpath "$THIS_DIR/..")"
PACKAGES_DIR="$PROJECT_ROOT/packages"

if command -v airfield >/dev/null 2>&1; then
    cd "$PROJECT_ROOT"
    airfield subpackages checkout
    airfield subpackages pull
    exit 0
fi

mkdir -p "$PACKAGES_DIR"

clone_or_pull() {
    local branch="$1"
    local url="$2"
    local name="$3"
    local dir="$PACKAGES_DIR/$name"

    if [ -d "$dir/.git" ]; then
        echo "Pulling $name ($branch)..."
        git -C "$dir" pull --ff-only origin "$branch"
    else
        echo "Cloning $url ($branch) -> $dir..."
        git clone -b "$branch" "$url" "$dir"
    fi
    git -C "$dir" submodule update --init --recursive
}

clone_or_pull master https://github.com/ut-av/amrl_msgs.git amrl_msgs
clone_or_pull master https://github.com/ut-av/av_description.git av_description
clone_or_pull master https://github.com/ut-av/av_imitation.git av_imitation
clone_or_pull master https://github.com/ut-av/av_navigation.git av_navigation
clone_or_pull master https://github.com/ut-av/av_recorder.git av_recorder
clone_or_pull master https://github.com/ut-av/av_sim.git av_sim
clone_or_pull main   https://github.com/ut-av/leg_detector.git leg_detector
clone_or_pull ros2   https://github.com/ut-av/ut_automata.git ut_automata
clone_or_pull master https://github.com/ut-av/orin_rp2_csi.git orin_rp2_csi
clone_or_pull master https://github.com/ut-av/simulator.git simulator
clone_or_pull v2.56.5-l4t36.4.4 https://github.com/nathantsoi/librealsense.git librealsense
