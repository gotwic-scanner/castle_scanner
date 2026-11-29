"""Legacy CSV discovery. Existing source files are always preserved."""
from pathlib import Path
import shutil

BASE = Path(__file__).resolve().parent
CSV_DIR = BASE / 'csv'

def migrate_root_csv():
    """Copy legacy root CSVs once so the SQLite importer can find them."""
    CSV_DIR.mkdir(parents=True, exist_ok=True)
    copied, errors = [], []
    for source in BASE.glob('*.csv'):
        try:
            destination = CSV_DIR / source.name
            index = 0
            while destination.exists():
                if source.read_bytes() == destination.read_bytes():
                    break
                index += 1
                destination = CSV_DIR / f'{source.stem}_migrated_{index}{source.suffix}'
            if destination.exists():
                continue
            shutil.copy2(str(source), str(destination))
            copied.append((source.name, destination.name))
        except OSError as exc:
            errors.append(f'{source.name}: {exc}')
    return copied, errors
