#!/usr/bin/env python3
"""
desktop.py — Vision-action loop for GUI automation.

Screenshot → Claude vision → xdotool action → repeat until goal met.

Usage:
    python3 desktop.py "click the submit button"
    python3 desktop.py "fill in the username field with 'kith'" --max-steps 10
    python3 desktop.py --screenshot-only   # just take a screenshot and describe what you see

Environment:
    ANTHROPIC_API_KEY  — Anthropic API key (or will attempt to load from Claude Code credentials)
    DISPLAY            — X display to capture (default: :0)
"""

import argparse
import base64
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

# ── API key resolution ────────────────────────────────────────────────────────

def get_api_key() -> str:
    """Load API key: env var first, then Claude Code credentials file."""
    key = os.environ.get("ANTHROPIC_API_KEY", "")
    if key:
        return key

    creds_path = Path.home() / ".claude" / ".credentials.json"
    if creds_path.exists():
        try:
            data = json.loads(creds_path.read_text())
            oauth = data.get("claudeAiOauth", {})
            token = oauth.get("accessToken", "")
            if token:
                return token
        except Exception:
            pass

    print("ERROR: No ANTHROPIC_API_KEY set and Claude Code credentials not found.", file=sys.stderr)
    sys.exit(1)


# ── Screenshot ────────────────────────────────────────────────────────────────

def take_screenshot(display: str = ":0") -> bytes:
    """Take a screenshot and return PNG bytes.

    Tries ImageMagick 'import', falls back to scrot (working around scrot's
    _000 counter suffix behaviour when run from subprocess).
    """
    env = os.environ.copy()
    env["DISPLAY"] = display

    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
        tmppath = f.name

    try:
        # ImageMagick import: reliable filename, works without a window manager
        subprocess.run(
            ["import", "-window", "root", tmppath],
            env=env,
            check=True,
            capture_output=True,
            timeout=15,
        )
        data = Path(tmppath).read_bytes()
        if data:
            return data

        # Fallback: scrot writes to <name>_000.png when run from subprocess
        scrot_path = tmppath[:-4] + "_000.png"
        if Path(scrot_path).exists():
            data = Path(scrot_path).read_bytes()
            if data:
                return data

        print(f"ERROR: Could not capture screenshot on display {display}. "
              "Is there an X session running?", file=sys.stderr)
        sys.exit(1)

    except subprocess.CalledProcessError as e:
        print(f"Screenshot failed: {e.stderr.decode()}", file=sys.stderr)
        sys.exit(1)
    finally:
        Path(tmppath).unlink(missing_ok=True)
        scrot_path = tmppath[:-4] + "_000.png"
        Path(scrot_path).unlink(missing_ok=True)


def get_screen_resolution(display: str = ":0") -> tuple[int, int]:
    """Return (width, height) of the display."""
    env = os.environ.copy()
    env["DISPLAY"] = display
    try:
        out = subprocess.check_output(
            ["xdotool", "getdisplaygeometry"],
            env=env, text=True, timeout=5,
        ).strip()
        w, h = out.split()
        return int(w), int(h)
    except Exception:
        return 1920, 1080  # safe default


# ── Claude vision call ────────────────────────────────────────────────────────

SYSTEM_PROMPT = """You are a desktop GUI automation agent. You receive a screenshot and a goal, then return a single JSON action to take.

Available actions:
- {"action": "click", "x": <int>, "y": <int>, "button": "left"|"right"|"middle"}
- {"action": "double_click", "x": <int>, "y": <int>}
- {"action": "type", "text": "<string>"}
- {"action": "key", "key": "<xdotool key name>"}  — e.g. Return, Tab, ctrl+a, ctrl+c
- {"action": "scroll", "x": <int>, "y": <int>, "direction": "up"|"down", "amount": <int>}
- {"action": "move", "x": <int>, "y": <int>}  — move mouse without clicking
- {"action": "wait", "seconds": <float>}  — pause before next step
- {"action": "done", "reason": "<string>"}  — goal is complete
- {"action": "fail", "reason": "<string>"}  — goal cannot be completed

Rules:
1. Return ONLY a JSON object — no markdown, no explanation, no code blocks.
2. Coordinates are pixel positions from the top-left of the screen (0,0).
3. Think carefully about what is visible before acting. If the goal is already met, return done.
4. One action per response. Be precise with coordinates — aim for the center of UI elements.
5. If you're unsure of a coordinate, err toward the center of the element.
"""


def ask_claude(screenshot_bytes: bytes, goal: str, history: list[dict], api_key: str) -> dict:
    """Send screenshot + goal to Claude, return parsed action dict."""
    import anthropic

    client = anthropic.Anthropic(api_key=api_key)

    b64 = base64.standard_b64encode(screenshot_bytes).decode()

    # Build conversation: history of prior actions + current screenshot
    messages = []

    # Include prior steps as context
    for step in history:
        messages.append({
            "role": "user",
            "content": f"Action taken: {json.dumps(step['action'])}\nResult: {step['result']}",
        })
        messages.append({
            "role": "assistant",
            "content": "Understood. Continuing.",
        })

    # Current step: screenshot + goal
    user_content = [
        {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": b64},
        },
        {
            "type": "text",
            "text": f"Goal: {goal}\n\nWhat is the single next action to take? Return only JSON.",
        },
    ]

    messages.append({"role": "user", "content": user_content})

    for attempt in range(3):
        try:
            response = client.messages.create(
                model="claude-opus-4-6",
                max_tokens=512,
                system=SYSTEM_PROMPT,
                messages=messages,
            )
            break
        except Exception as e:
            if "429" in str(e) or "rate_limit" in str(e).lower():
                wait = 20 * (attempt + 1)
                print(f"\n  Rate limited — waiting {wait}s...", end=" ", flush=True)
                time.sleep(wait)
                if attempt == 2:
                    raise
            else:
                raise

    text = response.content[0].text.strip()

    # Strip any accidental markdown code fences
    if text.startswith("```"):
        text = text.split("\n", 1)[1]
        text = text.rsplit("```", 1)[0].strip()

    return json.loads(text)


# ── Local vision call (Gemma 4 E2B) ─────────────────────────────────────────

OLLAMA_URL = "http://localhost:11434/api/generate"
VISION_MODEL = "gemma4:e2b"

VISION_PROMPT = """You are a desktop GUI automation agent. Look at this screenshot and return a single JSON action.

Available actions:
- {{"action": "click", "x": <int>, "y": <int>, "button": "left"}}
- {{"action": "double_click", "x": <int>, "y": <int>}}
- {{"action": "type", "text": "<string>"}}
- {{"action": "key", "key": "<xdotool key name>"}}
- {{"action": "scroll", "x": <int>, "y": <int>, "direction": "up"|"down", "amount": <int>}}
- {{"action": "wait", "seconds": <float>}}
- {{"action": "done", "reason": "<string>"}}
- {{"action": "fail", "reason": "<string>"}}

Goal: {goal}

Return ONLY a JSON object. No explanation, no markdown, no code blocks.
Coordinates are pixels from top-left (0,0). Aim for the center of UI elements."""


def ask_local_vision(screenshot_bytes: bytes, goal: str) -> dict | None:
    """Try local vision model (Gemma 4 E2B). Returns parsed action dict or None on failure."""
    b64 = base64.standard_b64encode(screenshot_bytes).decode()
    payload = json.dumps({
        "model": VISION_MODEL,
        "prompt": VISION_PROMPT.format(goal=goal),
        "images": [b64],
        "stream": False,
    }).encode()

    try:
        req = urllib.request.Request(
            OLLAMA_URL,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            result = json.loads(resp.read())
        text = result.get("response", "").strip()

        # Strip accidental markdown fences
        if text.startswith("```"):
            text = text.split("\n", 1)[1]
            text = text.rsplit("```", 1)[0].strip()

        action = json.loads(text)
        # Basic sanity check — must have an "action" key
        if "action" not in action:
            return None
        return action

    except Exception:
        return None


# ── xdotool executor ──────────────────────────────────────────────────────────

def execute_action(action: dict, display: str = ":0") -> str:
    """Execute a parsed action dict via xdotool. Returns a result string."""
    env = os.environ.copy()
    env["DISPLAY"] = display

    name = action.get("action")

    def run(*args, **kwargs):
        return subprocess.run(
            ["xdotool"] + list(args),
            env=env, check=True, capture_output=True, text=True,
            timeout=10, **kwargs
        )

    try:
        if name == "click":
            x, y = action["x"], action["y"]
            btn = {"left": "1", "middle": "2", "right": "3"}.get(action.get("button", "left"), "1")
            run("mousemove", "--sync", str(x), str(y))
            run("click", btn)
            return f"Clicked {action.get('button','left')} at ({x},{y})"

        elif name == "double_click":
            x, y = action["x"], action["y"]
            run("mousemove", "--sync", str(x), str(y))
            run("click", "--repeat", "2", "1")
            return f"Double-clicked at ({x},{y})"

        elif name == "type":
            text = action["text"]
            run("type", "--clearmodifiers", "--", text)
            return f"Typed: {text[:40]!r}"

        elif name == "key":
            key = action["key"]
            run("key", "--clearmodifiers", key)
            return f"Key: {key}"

        elif name == "scroll":
            x, y = action["x"], action["y"]
            amount = int(action.get("amount", 3))
            btn = "4" if action.get("direction") == "up" else "5"
            run("mousemove", "--sync", str(x), str(y))
            for _ in range(amount):
                run("click", btn)
            return f"Scrolled {action.get('direction','down')} {amount}x at ({x},{y})"

        elif name == "move":
            run("mousemove", "--sync", str(action["x"]), str(action["y"]))
            return f"Moved mouse to ({action['x']},{action['y']})"

        elif name == "wait":
            secs = float(action.get("seconds", 1))
            time.sleep(secs)
            return f"Waited {secs}s"

        elif name in ("done", "fail"):
            return action.get("reason", "")

        else:
            return f"Unknown action: {name}"

    except subprocess.CalledProcessError as e:
        return f"xdotool error: {e.stderr.strip()}"
    except Exception as e:
        return f"Error: {e}"


# ── Screenshot-only describe mode ─────────────────────────────────────────────

def describe_screenshot(screenshot_bytes: bytes, api_key: str) -> str:
    """Ask Claude to describe what's on screen."""
    import anthropic

    client = anthropic.Anthropic(api_key=api_key)
    b64 = base64.standard_b64encode(screenshot_bytes).decode()

    response = client.messages.create(
        model="claude-opus-4-6",
        max_tokens=1024,
        messages=[{
            "role": "user",
            "content": [
                {
                    "type": "image",
                    "source": {"type": "base64", "media_type": "image/png", "data": b64},
                },
                {"type": "text", "text": "Describe what you see on this desktop screenshot in detail. List all visible UI elements, windows, text, and their approximate positions."},
            ],
        }],
    )
    return response.content[0].text


# ── Main loop ─────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Desktop vision-action automation")
    parser.add_argument("goal", nargs="?", default="", help="What to accomplish")
    parser.add_argument("--max-steps", type=int, default=20, help="Max action steps (default: 20)")
    parser.add_argument("--display", default=os.environ.get("DISPLAY", ":0"), help="X display (default: :0)")
    parser.add_argument("--screenshot-only", action="store_true", help="Take screenshot and describe, then exit")
    parser.add_argument("--dry-run", action="store_true", help="Print actions but don't execute them")
    parser.add_argument("--save-screenshots", action="store_true", help="Save each step screenshot to /tmp/desktop-step-N.png")
    parser.add_argument("--delay", type=float, default=1.0, help="Seconds to wait after each action (default: 1.0)")
    parser.add_argument("--vision", choices=["auto", "local", "cloud"], default="auto",
                        help="Vision backend: auto=local first then Claude, local=Gemma4 only, cloud=Claude only (default: auto)")
    args = parser.parse_args()

    api_key = get_api_key()

    print(f"Display: {args.display}")
    w, h = get_screen_resolution(args.display)
    print(f"Resolution: {w}x{h}")

    # Screenshot-only mode
    if args.screenshot_only:
        print("Taking screenshot...")
        screenshot = take_screenshot(args.display)
        print(f"Screenshot: {len(screenshot)} bytes")
        print("\nAsking Claude to describe the screen...\n")
        description = describe_screenshot(screenshot, api_key)
        print(description)
        return

    if not args.goal:
        parser.error("goal is required (or use --screenshot-only)")

    print(f"Goal: {args.goal}")
    print(f"Max steps: {args.max_steps}")
    print("─" * 50)

    history = []

    for step in range(1, args.max_steps + 1):
        print(f"\nStep {step}/{args.max_steps}")

        # Take screenshot
        screenshot = take_screenshot(args.display)
        print(f"  Screenshot: {len(screenshot)//1024}KB")

        if args.save_screenshots:
            path = f"/tmp/desktop-step-{step}.png"
            Path(path).write_bytes(screenshot)
            print(f"  Saved: {path}")

        # Ask vision model (local → Claude fallback based on --vision flag)
        action = None
        if args.vision in ("auto", "local"):
            print("  Asking local vision...", end=" ", flush=True)
            action = ask_local_vision(screenshot, args.goal)
            if action:
                print(f"  [local] Action: {json.dumps(action)}")
            else:
                print("failed or unparseable", end="")
                if args.vision == "local":
                    print("\n  local-only mode — skipping step")
                    continue

        if action is None and args.vision in ("auto", "cloud"):
            print("\n  Falling back to Claude...", end=" ", flush=True)
            try:
                action = ask_claude(screenshot, args.goal, history, api_key)
                print(f"  [cloud] Action: {json.dumps(action)}")
            except json.JSONDecodeError as e:
                print(f"JSON parse error: {e}")
                continue
            except Exception as e:
                print(f"Claude error: {e}")
                break

        if action is None:
            print("  No action returned — skipping step")
            continue

        # Terminal actions
        if action.get("action") == "done":
            print(f"\nDone: {action.get('reason', 'Goal complete')}")
            break
        elif action.get("action") == "fail":
            print(f"\nFailed: {action.get('reason', 'Cannot complete goal')}")
            sys.exit(1)

        # Execute
        if args.dry_run:
            result = "dry-run (not executed)"
            print(f"  [DRY RUN] Would execute: {json.dumps(action)}")
        else:
            result = execute_action(action, args.display)
            print(f"  Result: {result}")

        history.append({"action": action, "result": result})

        # Wait after action
        if args.delay > 0 and action.get("action") != "wait":
            time.sleep(args.delay)

    else:
        print(f"\nReached max steps ({args.max_steps}) without completing goal.")
        sys.exit(1)


if __name__ == "__main__":
    main()
