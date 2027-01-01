"""Lance Ma Maison, applique les mises à jour et revient en arrière si l'une d'elles plante."""
import shutil, signal, subprocess, sys, time
from pathlib import Path
import os

BASE = Path(__file__).parent
DATA = Path(os.environ.get("DATA_DIR", "/data"))
NEW = DATA / "app"
child = None


def version(d):
    try:
        return tuple(int(x) for x in (d / "VERSION").read_text().strip().split("."))
    except (OSError, ValueError):
        return ()


def stop(*_):
    if child:
        child.terminate()
    sys.exit(0)


signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGINT, stop)
while True:
    updated = (NEW / "server.py").exists() and version(NEW) > version(BASE)
    where = NEW if updated else BASE
    print("Ma Maison", ".".join(map(str, version(where))), flush=True)
    t = time.time()
    child = subprocess.Popen([sys.executable, str(where / "server.py")])
    code = child.wait()
    if code == 42:          # redémarrage demandé après une mise à jour
        continue
    if updated and time.time() - t < 30:
        print("La mise à jour plante : retour à la version précédente", flush=True)
        bad, old = DATA / "app.bad", DATA / "app.old"
        shutil.rmtree(bad, ignore_errors=True)
        NEW.rename(bad)
        if old.exists():
            old.rename(NEW)
        continue
    time.sleep(3)
