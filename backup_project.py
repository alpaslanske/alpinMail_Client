import os
import zipfile
from datetime import datetime
from pathlib import Path

def create_clean_backup():
    root_dir = Path(".").resolve()
    timestamp = datetime.now().strftime("%Y%m%d_%H%M")
    zip_filename = root_dir.parent / f"{root_dir.name}_yedek_{timestamp}.zip"

    # .gitignore dosyasını oku
    gitignore_path = root_dir / ".gitignore"
    patterns = []
    if gitignore_path.exists():
        with open(gitignore_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#"):
                    patterns.append(line)

    # Her zaman hariç tutulacak kritik sistem klasörleri
    always_ignore = {".git", "__pycache__", ".venv", "venv", ".idea", ".vscode"}

    try:
        import pathspec
        spec = pathspec.PathSpec.from_lines("gitwildmatch", patterns)
    except ImportError:
        spec = None

    with zipfile.ZipFile(zip_filename, "w", zipfile.ZIP_DEFLATED) as zf:
        for current_root, dirs, files in os.walk(root_dir):
            rel_root = Path(current_root).relative_to(root_dir)

            # Hariç tutulan dizinlere hiç girme (performans ve temizlik için)
            dirs[:] = [
                d for d in dirs
                if d not in always_ignore
                and not (spec and spec.match_file(str(rel_root / d) + "/"))
            ]

            for file in files:
                if file.endswith(".pyc") or file == zip_filename.name:
                    continue
                rel_file = rel_root / file
                rel_str = str(rel_file).replace("\\", "/")

                if spec and spec.match_file(rel_str):
                    continue
                # pathspec yoksa basit eşleşme kontrolü yap
                if not spec and any(
                    p.strip("/") in rel_str.split("/") or rel_file.match(p)
                    for p in patterns
                ):
                    continue

                zf.write(Path(current_root) / file, arcname=rel_str)

    print(f"Yedek oluşturuldu: {zip_filename}")

if __name__ == "__main__":
    create_clean_backup()
