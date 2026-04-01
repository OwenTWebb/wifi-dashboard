#!/bin/bash
set -e

cd "$(dirname "$0")"

# Check Python
if ! command -v python3 &>/dev/null; then
  echo "Error: python3 not found. Install it from https://www.python.org" && exit 1
fi

# Create venv if it doesn't exist
if [ ! -d ".venv" ]; then
  echo "Creating virtual environment..."
  python3 -m venv .venv
fi

source .venv/bin/activate

# Install dependencies if needed
pip install -q -r requirements.txt

echo ""
echo "  WiFi Dashboard"
echo "  Open http://localhost:5000 in your browser"
echo "  Press Ctrl+C to stop"
echo ""

python app.py
