#!/usr/bin/env bash
# Start the Drawing Plotter dashboard (or just open it if it's already running).
# Used by the "Drawing Plotter" desktop launcher. Close this window or press Ctrl+C to stop the dashboard.
URL="http://127.0.0.1:8766/"
cd "$(dirname "$(readlink -f "$0")")" || exit 1

if ss -ltn 2>/dev/null | grep -qE ':8766 '; then
    echo "Dashboard already running - opening $URL"
    xdg-open "$URL" >/dev/null 2>&1 &
    sleep 2
    exit 0
fi

echo "Starting the Drawing Plotter dashboard..."
echo "Keep this window open while you print. Close it (or press Ctrl+C) to stop the dashboard."
echo
"$HOME/.venvs/certplot/bin/python" draw_dashboard.py
status=$?
if [ $status -ne 0 ]; then
    echo
    echo "The dashboard stopped with an error (code $status). Press Enter to close this window."
    read -r
fi
