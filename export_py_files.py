from pathlib import Path

output_file = "ALL_PY_FILES.txt"

with open(output_file, "w", encoding="utf-8") as out:
    out.write("=== PYTHON FILE EXPORT ===\n\n")

    for py_file in sorted(Path(".").rglob("*.py")):

        # Skip virtual environments and cache folders
        if any(part.lower() in {
            "venv",
            ".venv",
            "__pycache__",
            ".git",
            "node_modules"
        } for part in py_file.parts):
            continue

        out.write("\n" + "=" * 100 + "\n")
        out.write(f"FILE: {py_file}\n")
        out.write("=" * 100 + "\n\n")

        try:
            content = py_file.read_text(
                encoding="utf-8",
                errors="replace"
            )
            out.write(content)
        except Exception as e:
            out.write(f"\nERROR READING FILE: {e}\n")

        out.write("\n\n")

print(f"Done! Output saved to: {output_file}")