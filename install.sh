#!/bin/bash
set -e

echo "desktop — install check"
echo ""

MISSING=0

if ! command -v xdotool &>/dev/null; then
    echo "  MISSING: xdotool — install with: sudo apt install xdotool"
    MISSING=1
else
    echo "  OK: xdotool"
fi

if command -v import &>/dev/null; then
    echo "  OK: imagemagick (import)"
elif command -v scrot &>/dev/null; then
    echo "  OK: scrot (screenshot fallback)"
else
    echo "  MISSING: no screenshot tool — install with: sudo apt install imagemagick"
    MISSING=1
fi

if python3 -c "import anthropic" 2>/dev/null; then
    echo "  OK: anthropic python package"
else
    echo "  Installing anthropic..."
    pip install --quiet anthropic
    echo "  OK: anthropic installed"
fi

echo ""

if [ "$MISSING" = "1" ]; then
    echo "Please install missing system dependencies above, then run this script again."
    exit 1
fi

echo "All set. Run it with:"
echo ""
echo "  export ANTHROPIC_API_KEY=your-key-here"
echo "  python3 desktop.py \"click the Submit button\""
echo ""
echo "Or with a local Ollama vision model:"
echo ""
echo "  python3 desktop.py --vision local \"click OK\""
