"""List available Gemini flash-lite models using official google-genai SDK."""

import os
import sys
from google import genai

def main() -> int:
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        print("Error: GEMINI_API_KEY environment variable is not set.", file=sys.stderr)
        return 1

    try:
        client = genai.Client(api_key=api_key)
        print("Querying available Gemini models...")
        found = False
        for model in client.models.list():
            if "flash" in model.name.lower() or "lite" in model.name.lower():
                print(f"- {model.name} (display name: {getattr(model, 'display_name', 'N/A')})")
                found = True
        if not found:
            print("No flash/lite models found in client.models.list(). Printing all models:")
            for model in client.models.list():
                print(f"- {model.name}")
    except Exception as exc:
        print(f"Error listing models: {exc}", file=sys.stderr)
        return 1

    return 0

if __name__ == "__main__":
    raise SystemExit(main())
